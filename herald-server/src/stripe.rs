//! What Herald asks Stripe: who checked out, and for which subscriptions.

use std::sync::LazyLock;

use crate::billing::parse_tier;
use crate::config::Config;
use crate::error::HeraldError;

/// The one client for every call to Stripe, so that connections are reused.
pub static STRIPE: LazyLock<reqwest::Client> = LazyLock::new(reqwest::Client::new);

/// Read from Stripe. An error fails the event, so that Stripe delivers it again.
pub async fn get(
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
pub fn unclear(what: &str) -> HeraldError {
    HeraldError::Internal(format!("unclear answer from stripe: {what}"))
}

/// One page of checkouts, and whether more follow.
pub async fn checkout_page(
    config: &Config,
    query: &[(&str, &str)],
) -> Result<(Vec<serde_json::Value>, bool), HeraldError> {
    let mut page = get(config, "/v1/checkout/sessions", query).await?;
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
pub async fn checkouts(config: &Config) -> Result<Vec<serde_json::Value>, HeraldError> {
    let mut all = Vec::new();
    let mut last = String::new();
    loop {
        let mut query = vec![("status", "complete"), ("limit", "100")];
        if !last.is_empty() {
            query.push(("starting_after", &last));
        }
        let (found, more) = checkout_page(config, &query).await?;
        let next = found
            .last()
            .and_then(|checkout| checkout["id"].as_str())
            .unwrap_or(&last);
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
pub fn purchases(
    checkouts: &[serde_json::Value],
    customer_id: &str,
) -> Result<Vec<(String, String)>, HeraldError> {
    let mut bought = Vec::new();
    for checkout in checkouts
        .iter()
        .filter(|c| c["client_reference_id"] == *customer_id)
    {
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
