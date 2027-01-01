//! Stripe billing integration for Herald tiers.
//!
//! Stripe handles: receipts, failed payment emails, dunning, retries.
//! Herald handles: on a signed event about a paid checkout or a subscription,
//! it asks Stripe which subscriptions still run and sets the tier to match.
//! Relay operators can also run `herald-server set-tier CUSTOMER_ID TIER`, and
//! `herald-server paid-accounts` to compare stored tiers with payments.
//! `POST /account/tier` is reserved and always responds with HTTP 403.

use std::sync::LazyLock;
use std::time::Duration;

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
    let tier_str = tier_name(new_tier);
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

/// Set a customer's tier from what Stripe says about their subscriptions now.
///
/// An event only says that something changed. Its order, its copies and its age
/// don't matter, because the answer never comes from the event itself. When
/// anything here fails, the event isn't answered as handled, and its next
/// delivery does all of this again.
async fn reconcile(
    state: &AppState,
    customer_id: &str,
    paid: Option<(&str, &str)>,
) -> Result<(), HeraldError> {
    let mut conn = state.redis.clone();
    let known = format!("stripe_subscriptions:{customer_id}");
    // Accounts that paid before this record existed are looked up once.
    if !conn.hexists(&known, COMPLETE).await? {
        let mut found = purchases(&checkouts(&state.config).await?, customer_id)?;
        found.push((COMPLETE.into(), String::new()));
        let _: () = conn.hset_multiple(&known, &found).await?;
    }
    if let Some((subscription, tier)) = paid {
        let _: () = conn.hset(&known, subscription, tier).await?;
    }

    // Only the last of several checks at once may write. It began after the
    // others had recorded their subscriptions, so it asked about those too.
    let turn_key = format!("stripe_check:{customer_id}");
    let turn: u64 = conn.incr(&turn_key, 1).await?;
    let subscriptions: Vec<(String, String)> = conn.hgetall(&known).await?;
    let tier = entitled(&state.config, &subscriptions).await?;
    let records = tier_records(&mut conn, customer_id, tier).await?;
    let mut script = redis::cmd("EVAL");
    script
        .arg("if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
              local records = {}
              for i = 2, #KEYS do
                records[#records + 1] = KEYS[i]
                records[#records + 1] = ARGV[i]
              end
              redis.call('MSET', unpack(records))
              return 1")
        .arg(1 + records.len())
        .arg(&turn_key);
    for (key, _) in &records {
        script.arg(key);
    }
    script.arg(turn);
    for (_, value) in &records {
        script.arg(value);
    }
    let applied: bool = script.query_async(&mut conn).await?;
    tracing::info!(customer_id, applied, "billing checked");
    Ok(())
}

/// Marks a customer's record of subscriptions as complete. No subscription has this id.
const COMPLETE: &str = "complete";

/// The highest tier among the subscriptions that Stripe still counts as running.
/// While Stripe retries a failed payment, the subscription keeps its tier. An
/// answer that doesn't say whether one runs is an error, never an ended one.
async fn entitled(
    config: &Config,
    subscriptions: &[(String, String)],
) -> Result<Tier, HeraldError> {
    let mut tier = Tier::Free;
    for (id, name) in subscriptions.iter().filter(|(id, _)| id != COMPLETE) {
        let subscription = stripe_get(config, &format!("/v1/subscriptions/{id}"), &[]).await?;
        match subscription["status"].as_str() {
            _ if subscription["id"] != **id => return Err(unclear("another subscription")),
            Some("active" | "trialing" | "past_due") => tier = tier.max(parse_tier(name)?),
            Some("canceled" | "unpaid" | "paused" | "incomplete" | "incomplete_expired") => {}
            _ => return Err(unclear("no known status of a subscription")),
        }
    }
    Ok(tier)
}

/// The relay operator's check, which changes nothing: each account with a paid
/// tier, and the tier that Stripe says is paid for.
pub async fn paid_accounts(
    conn: &mut redis::aio::ConnectionManager,
    config: &Config,
) -> Result<Vec<String>, HeraldError> {
    let bought = checkouts(config).await?;
    let mut keys: Vec<String> = Vec::new();
    {
        let mut found = conn.scan_match::<_, String>("tier:*").await?;
        while let Some(key) = found.next_item().await {
            keys.push(key);
        }
    }
    keys.sort();
    keys.dedup();
    let mut lines = Vec::new();
    for key in keys {
        let stored: String = conn.get(&key).await?;
        let customer_id = &key["tier:".len()..];
        if stored != "free" {
            let paid = match purchases(&bought, customer_id) {
                Ok(own) => tier_name(entitled(config, &own).await?),
                Err(_) => "something unclear in Stripe",
            };
            lines.push(format!("{customer_id:?} has {stored} and pays for {paid}"));
        }
    }
    Ok(lines)
}

fn tier_name(tier: Tier) -> &'static str {
    match tier {
        Tier::Free => "free",
        Tier::Standard => "standard",
        Tier::Pro => "pro",
        Tier::Enterprise => "enterprise",
    }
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

    // Stripe gives up on a slow answer, and delivers the event again after an error.
    tokio::time::timeout(Duration::from_secs(15), handle_event(&state, &event))
        .await
        .map_err(|_| HeraldError::Internal("billing check timed out".into()))??;
    Ok(StatusCode::OK)
}

async fn handle_event(state: &AppState, event: &serde_json::Value) -> Result<(), HeraldError> {
    let event_type = event["type"].as_str().unwrap_or("");
    match event_type {
        // A delayed payment method completes the session unpaid, and a second
        // event follows once the money has arrived.
        "checkout.session.completed" | "checkout.session.async_payment_succeeded" => {
            let session = &event["data"]["object"];
            if session["payment_status"].as_str() != Some("paid") {
                tracing::info!("checkout not paid yet, tier unchanged");
                return Ok(());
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

            parse_tier(tier)?;
            reconcile(state, customer_id, Some((subscription, tier))).await
        }
        "customer.subscription.updated" | "customer.subscription.deleted" => {
            let subscription = event["data"]["object"]["id"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing subscription id".into()))?;
            // The checkout that began the subscription names the customer.
            let (found, more) =
                checkout_page(&state.config, &[("subscription", subscription)]).await?;
            let owner = found.first().map(|checkout| &checkout["client_reference_id"]);
            if more
                || found.iter().any(|checkout| {
                    checkout["subscription"] != *subscription
                        || Some(&checkout["client_reference_id"]) != owner
                })
            {
                return Err(unclear("no single owner of a subscription"));
            }
            match owner.and_then(|owner| owner.as_str()) {
                Some(customer_id) => reconcile(state, customer_id, None).await,
                None => Ok(()), // not one of Herald's
            }
        }
        _ => {
            tracing::debug!(event_type = event_type, "unhandled stripe event");
            Ok(())
        }
    }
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
    let params = [
        ("mode", "subscription"),
        ("client_reference_id", customer_id),
        ("line_items[0][price]", price_id),
        ("line_items[0][quantity]", "1"),
        ("metadata[herald_tier]", tier),
        ("metadata[herald_customer_id]", customer_id),
        ("success_url", &format!("{base_url}/docs?upgraded={tier}")),
        ("cancel_url", &format!("{base_url}/docs")),
    ];

    let resp = STRIPE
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

static STRIPE: LazyLock<reqwest::Client> = LazyLock::new(reqwest::Client::new);

/// Read from Stripe. An error fails the event, so that Stripe delivers it again.
async fn stripe_get(
    config: &Config,
    path: &str,
    query: &[(&str, &str)],
) -> Result<serde_json::Value, HeraldError> {
    let api_key = config
        .stripe_api_key
        .as_deref()
        .ok_or_else(|| HeraldError::Internal("billing not configured".into()))?;
    STRIPE
        .get(format!("{}{path}", config.stripe_api_url))
        .basic_auth(api_key, None::<&str>)
        .query(query)
        .send()
        .await
        .and_then(|response| response.error_for_status())
        .map_err(|e| HeraldError::Internal(format!("stripe request failed: {e}")))?
        .json()
        .await
        .map_err(|e| HeraldError::Internal(format!("stripe response parse failed: {e}")))
}

/// Stripe answered, but not in a way that may change anyone's tier. The event
/// fails, so that Stripe delivers it again.
fn unclear(what: &str) -> HeraldError {
    HeraldError::Internal(format!("unclear answer from stripe: {what}"))
}

/// One page of checkouts, and whether more follow.
async fn checkout_page(
    config: &Config,
    query: &[(&str, &str)],
) -> Result<(Vec<serde_json::Value>, bool), HeraldError> {
    let mut page = stripe_get(config, "/v1/checkout/sessions", query).await?;
    let more = page["has_more"].as_bool();
    match (page["data"].take(), more) {
        (serde_json::Value::Array(found), Some(more))
            // Stripe says null for a checkout that isn't Herald's. A missing owner says nothing.
            if found.iter().all(|checkout| {
                let owner = checkout.get("client_reference_id");
                checkout["id"].is_string() && owner.is_some_and(|o| o.is_string() || o.is_null())
            }) =>
        {
            Ok((found, more))
        }
        _ => Err(unclear("an incomplete list of checkouts")),
    }
}

/// Every completed checkout.
async fn checkouts(config: &Config) -> Result<Vec<serde_json::Value>, HeraldError> {
    let mut all = Vec::new();
    let mut last = String::new();
    loop {
        let mut query = vec![("status", "complete"), ("limit", "100")];
        if !last.is_empty() {
            query.push(("starting_after", &last));
        }
        let (found, more) = checkout_page(config, &query).await?;
        let next = found.last().and_then(|checkout| checkout["id"].as_str()).unwrap_or(&last);
        if more && next == last {
            return Err(unclear("a list of checkouts that doesn't go on"));
        }
        last = next.to_string();
        all.extend(found);
        if !more {
            return Ok(all);
        }
    }
}

/// The subscription and tier of each of a customer's paid checkouts.
fn purchases(
    checkouts: &[serde_json::Value],
    customer_id: &str,
) -> Result<Vec<(String, String)>, HeraldError> {
    let mut bought = Vec::new();
    for checkout in checkouts.iter().filter(|c| c["client_reference_id"] == *customer_id) {
        match (
            checkout["payment_status"].as_str(),
            checkout["subscription"].as_str(),
            checkout["metadata"]["herald_tier"].as_str(),
        ) {
            (Some("unpaid" | "no_payment_required"), _, _) => {}
            (Some("paid"), Some(subscription), Some(tier)) if parse_tier(tier).is_ok() => {
                bought.push((subscription.into(), tier.into()));
            }
            _ => return Err(unclear("a checkout without its subscription or tier")),
        }
    }
    Ok(bought)
}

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
