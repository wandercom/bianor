use axum::body::Bytes;
use axum::extract::{Path, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::IntoResponse;
use axum::Json;
use base64::Engine as _;
use serde_json::json;

use crate::auth;
use crate::config::Tier;
use crate::crypto;
use crate::error::HeraldError;
use crate::queue::{self, Message};
use crate::state::AppState;

/// POST /:customer_id/:endpoint_name
/// Inbound webhook ingestion endpoint.
pub async fn ingest_webhook(
    State(state): State<AppState>,
    Path((customer_id, endpoint_name)): Path<(String, String)>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<impl IntoResponse, HeraldError> {
    let received_at = queue::now_nanos();
    // Validate path components — colons break Redis key structure
    if customer_id.contains(':') || endpoint_name.contains(':') {
        return Err(HeraldError::BadRequest(
            "customer_id and endpoint_name must not contain colons".into(),
        ));
    }

    let mut conn = state.redis.clone();
    let started = queue::admission_sequence(&mut conn).await?;
    let endpoint = format!("{customer_id}/{endpoint_name}");

    // Check per-customer ingest auth (if configured)
    if let Some(ingest_auth) = auth::load_ingest_auth(
        &mut conn,
        &customer_id,
        &state.config.service_encryption_key,
    )
    .await?
    {
        auth::validate_ingest_auth(&ingest_auth, &headers, &body)?;
    }

    // Look up account tier (for now, default to Free if not found)
    let tier = lookup_tier(&mut conn, &customer_id).await;
    let limits = tier.limits();

    // C003: Check payload size
    if body.len() > limits.max_payload_bytes {
        return Err(HeraldError::PayloadTooLarge {
            size: body.len(),
            limit: limits.max_payload_bytes,
        });
    }

    // Keep the public payload fingerprint independent of delivery identity.
    let fp = crypto::fingerprint(&body);
    let delivery = delivery_digest(&headers);

    // Compute unique message ID
    let message_id = ingest_message_id(&endpoint, received_at, &body, delivery.as_deref());

    // Load per-customer config (encryption mode, retention override)
    let customer_config = auth::load_customer_config(&mut conn, &customer_id).await?;

    // C002: Encrypt body based on customer config
    let (stored_body, encryption_label) = match customer_config.encryption {
        auth::EncryptionMode::Service => (
            crypto::encrypt(&state.config.service_encryption_key, &body)?,
            "service",
        ),
        auth::EncryptionMode::None => (body.to_vec(), "none"),
    };

    // Encrypt headers (always service key — headers may contain auth tokens)
    let headers_json = serialize_headers(&headers);
    let encrypted_headers = crypto::encrypt(
        &state.config.service_encryption_key,
        headers_json.as_bytes(),
    )?;
    let headers_b64 = base64::engine::general_purpose::STANDARD.encode(&encrypted_headers);

    let msg = Message {
        message_id: message_id.clone(),
        fingerprint: fp.clone(),
        endpoint: endpoint_name.clone(),
        headers: Some(headers_b64),
        body: stored_body,
        encryption: encryption_label.to_string(),
        key_version: None,
        received_at,
        deliver_count: 0,
    };

    let retention_secs = customer_config.effective_retention_secs(limits.retention.as_secs());
    if !queue::enqueue(
        &mut conn,
        &customer_id,
        &msg,
        delivery.as_deref(),
        started,
        &state.config.service_encryption_key,
        retention_secs,
        &limits,
    )
    .await?
    {
        tracing::info!(
            fingerprint = %fp,
            endpoint = %endpoint,
            "deduplicated at ingestion"
        );
        return Ok((
            StatusCode::OK,
            Json(json!({
                "object": "ingest_result",
                "fingerprint": crypto::wire_fingerprint(&fp),
                "deduplicated": true,
            })),
        ));
    }

    Ok((
        StatusCode::OK,
        Json(json!({
            "object": "ingest_result",
            "message_id": crypto::wire_message_id(&message_id),
            "fingerprint": crypto::wire_fingerprint(&fp),
            "received_at": queue::nanos_to_seconds(received_at),
            "received_at_ns": received_at.to_string(),
        })),
    ))
}

fn ingest_message_id(
    endpoint: &str,
    received_at: u128,
    body: &[u8],
    delivery: Option<&str>,
) -> String {
    // Concurrent requests can share a timestamp. A colon cannot occur in a
    // validated endpoint, so tagged inputs stay distinct from untagged ones.
    match delivery {
        Some(digest) => crypto::message_id(&format!(":{digest}:{endpoint}"), received_at, body),
        None => crypto::message_id(endpoint, received_at, body),
    }
}

const DELIVERY_HEADERS: [&str; 4] = [
    "x-github-delivery",
    "webhook-id",
    "svix-id",
    "idempotency-key",
];

/// An invalid first nonempty value selects body-based deduplication.
fn delivery_digest(headers: &HeaderMap) -> Option<String> {
    for name in DELIVERY_HEADERS {
        for value in headers.get_all(name).iter() {
            let bytes = value.as_bytes();
            if bytes.is_empty() {
                continue;
            }
            if bytes.len() > 200 || !bytes.iter().all(|b| matches!(*b, b' '..=b'~')) {
                return None;
            }
            let id = value.to_str().ok()?;
            return Some(crypto::fingerprint(format!("{name}:{id}").as_bytes()));
        }
    }
    None
}

/// The old writer stored a JSON header map inside the encrypted envelope.
pub(crate) fn legacy_delivery_digest(key: &[u8; 32], envelope: &str) -> Option<String> {
    let encrypted = base64::engine::general_purpose::STANDARD
        .decode(envelope)
        .ok()?;
    let plaintext = crypto::decrypt(key, &encrypted).ok()?;
    stored_delivery_digest(&plaintext)
}

fn stored_delivery_digest(plaintext: &[u8]) -> Option<String> {
    let values: std::collections::HashMap<String, String> =
        serde_json::from_slice(plaintext).ok()?;
    let mut headers = HeaderMap::new();
    for (name, value) in values {
        let name = axum::http::HeaderName::from_bytes(name.as_bytes()).ok()?;
        headers.insert(name, value.parse().ok()?);
    }
    delivery_digest(&headers)
}

/// Serialize relevant request headers to JSON.
fn serialize_headers(headers: &HeaderMap) -> String {
    let mut map = serde_json::Map::new();
    for (name, value) in headers.iter() {
        // The envelope holds one value per name. Preserve the same first
        // nonempty delivery value that admission selected.
        if DELIVERY_HEADERS.contains(&name.as_str())
            && map
                .get(name.as_str())
                .and_then(serde_json::Value::as_str)
                .is_some_and(|v| !v.is_empty())
        {
            continue;
        }
        if DELIVERY_HEADERS.contains(&name.as_str()) {
            // A non-ASCII value must stay nonempty and invalid on readback.
            // Dropping it would promote a later ID during migration.
            let stored = String::from_utf8_lossy(value.as_bytes()).into_owned();
            map.insert(name.to_string(), serde_json::Value::String(stored));
        } else if let Ok(v) = value.to_str() {
            map.insert(name.to_string(), serde_json::Value::String(v.to_string()));
        }
    }
    serde_json::Value::Object(map).to_string()
}

/// Look up the tier for a customer. Falls back to Free if unknown.
async fn lookup_tier(conn: &mut redis::aio::MultiplexedConnection, customer_id: &str) -> Tier {
    let tier_str: Option<String> = redis::cmd("GET")
        .arg(format!("tier:{customer_id}"))
        .query_async(conn)
        .await
        .unwrap_or(None);

    match tier_str.as_deref() {
        Some("standard") => Tier::Standard,
        Some("pro") => Tier::Pro,
        Some("enterprise") => Tier::Enterprise,
        _ => Tier::Free,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distinct_deliveries_at_the_same_instant_have_separate_message_ids() {
        let id = |value: &str| {
            let mut headers = HeaderMap::new();
            headers.insert("webhook-id", value.parse().unwrap());
            ingest_message_id(
                "account/inbox",
                123,
                b"yes",
                delivery_digest(&headers).as_deref(),
            )
        };
        assert_ne!(id("first"), id("second"));
        assert_ne!(id("first"), id(""));
    }

    #[test]
    fn delivery_identity_uses_the_first_nonempty_header() {
        let mut headers = HeaderMap::new();
        assert_eq!(delivery_digest(&headers), None);
        headers.insert("idempotency-key", "one".parse().unwrap());
        let first = delivery_digest(&headers).unwrap();
        headers.insert("idempotency-key", "two".parse().unwrap());
        assert_ne!(delivery_digest(&headers).unwrap(), first);
        headers.insert("svix-id", "one".parse().unwrap());
        let second = delivery_digest(&headers).unwrap();
        assert_ne!(first, second);
        headers.insert("webhook-id", "".parse().unwrap());
        assert_eq!(delivery_digest(&headers).unwrap(), second);
        headers.insert("webhook-id", "one".parse().unwrap());
        assert_ne!(delivery_digest(&headers).unwrap(), second);
        headers.insert("X-GitHub-Delivery", "one".parse().unwrap());
        assert_eq!(
            delivery_digest(&headers).unwrap(),
            crypto::fingerprint(b"x-github-delivery:one")
        );
    }

    #[test]
    fn first_header_value_survives_storage() {
        let mut headers = HeaderMap::new();
        headers.append("webhook-id", "".parse().unwrap());
        headers.append("webhook-id", "first".parse().unwrap());
        headers.append("webhook-id", "last".parse().unwrap());
        assert_eq!(
            delivery_digest(&headers),
            Some(crypto::fingerprint(b"webhook-id:first"))
        );
        assert_eq!(
            stored_delivery_digest(serialize_headers(&headers).as_bytes()),
            delivery_digest(&headers)
        );
    }

    #[test]
    fn legacy_map_only_identifies_the_surviving_value() {
        let legacy = br#"{"webhook-id":"last"}"#;
        assert_eq!(
            stored_delivery_digest(legacy),
            Some(crypto::fingerprint(b"webhook-id:last"))
        );
    }

    #[test]
    fn invalid_first_value_cannot_promote_a_later_id_in_storage() {
        let mut headers = HeaderMap::new();
        headers.append(
            "webhook-id",
            axum::http::HeaderValue::from_bytes(b"\xff").unwrap(),
        );
        headers.append("webhook-id", "later".parse().unwrap());
        headers.insert("svix-id", "fallback".parse().unwrap());
        assert_eq!(delivery_digest(&headers), None);
        assert_eq!(
            stored_delivery_digest(serialize_headers(&headers).as_bytes()),
            None
        );
    }

    #[test]
    fn invalid_first_id_falls_back_to_body() {
        let mut headers = HeaderMap::new();
        headers.insert("svix-id", "later".parse().unwrap());
        headers.insert("webhook-id", "a".repeat(200).parse().unwrap());
        assert!(delivery_digest(&headers).is_some());
        headers.insert("webhook-id", "a".repeat(201).parse().unwrap());
        assert_eq!(delivery_digest(&headers), None);
        headers.insert(
            "webhook-id",
            axum::http::HeaderValue::from_bytes(b"\xff").unwrap(),
        );
        assert_eq!(delivery_digest(&headers), None);
    }
}
