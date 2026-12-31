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
    ingest(
        &mut state.redis.clone(),
        &state.config.service_encryption_key,
        &customer_id,
        &endpoint_name,
        headers,
        &body,
    )
    .await
}

async fn ingest(
    conn: &mut redis::aio::MultiplexedConnection,
    service_key: &[u8; 32],
    customer_id: &str,
    endpoint_name: &str,
    headers: HeaderMap,
    body: &[u8],
) -> Result<(StatusCode, Json<serde_json::Value>), HeraldError> {
    let received_at = queue::now_nanos();
    // Validate path components — colons break Redis key structure
    if customer_id.contains(':') || endpoint_name.contains(':') {
        return Err(HeraldError::BadRequest(
            "customer_id and endpoint_name must not contain colons".into(),
        ));
    }

    let endpoint = format!("{customer_id}/{endpoint_name}");
    // Keep the public payload fingerprint independent of delivery identity.
    let fp = crypto::fingerprint(body);
    let delivery = delivery_digest(&headers);
    let admission =
        queue::begin_admission(conn, customer_id, endpoint_name, &fp, delivery.as_deref()).await?;

    let result = async {
        // Check per-customer ingest auth (if configured)
        if let Some(ingest_auth) = auth::load_ingest_auth(conn, customer_id, service_key).await? {
            auth::validate_ingest_auth(&ingest_auth, &headers, body)?;
        }

        // Look up account tier (for now, default to Free if not found)
        let tier = lookup_tier(conn, customer_id).await;
        let limits = tier.limits();

        // C003: Check payload size
        if body.len() > limits.max_payload_bytes {
            return Err(HeraldError::PayloadTooLarge {
                size: body.len(),
                limit: limits.max_payload_bytes,
            });
        }

        // Compute unique message ID
        let message_id = ingest_message_id(&endpoint, received_at, body, delivery.as_deref());

        // C002: Encrypt body based on customer config
        let (stored_body, encryption_label) = match admission.config.encryption {
            auth::EncryptionMode::Service => (crypto::encrypt(service_key, body)?, "service"),
            auth::EncryptionMode::None => (body.to_vec(), "none"),
        };

        // Encrypt headers (always service key — headers may contain auth tokens)
        let headers_json = serialize_headers(&headers);
        let encrypted_headers = crypto::encrypt(service_key, headers_json.as_bytes())?;
        let headers_b64 = base64::engine::general_purpose::STANDARD.encode(&encrypted_headers);

        let msg = Message {
            message_id: message_id.clone(),
            fingerprint: fp.clone(),
            endpoint: endpoint_name.to_owned(),
            headers: Some(headers_b64),
            body: stored_body,
            encryption: encryption_label.to_string(),
            key_version: None,
            received_at,
            deliver_count: 0,
        };

        let queued = queue::enqueue(
            conn,
            customer_id,
            &msg,
            delivery.as_deref(),
            &admission,
            service_key,
            &limits,
        )
        .await?;
        Ok((queued, message_id))
    }
    .await;
    let (queued, message_id) = match result {
        Ok(value) => value,
        Err(error) => {
            admission.cancel(conn).await?;
            return Err(error);
        }
    };
    let response = if queued {
        json!({
            "object": "ingest_result",
            "message_id": crypto::wire_message_id(&message_id),
            "fingerprint": crypto::wire_fingerprint(&fp),
            "received_at": queue::nanos_to_seconds(received_at),
            "received_at_ns": received_at.to_string(),
        })
    } else {
        tracing::info!(fingerprint = %fp, endpoint = %endpoint, "deduplicated at ingestion");
        json!({
            "object": "ingest_result",
            "fingerprint": crypto::wire_fingerprint(&fp),
            "deduplicated": true,
        })
    };
    Ok((StatusCode::OK, Json(response)))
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
    use redis::AsyncCommands;

    async fn post(
        conn: &redis::aio::MultiplexedConnection,
        id: Option<&str>,
        body: &[u8],
    ) -> Result<serde_json::Value, HeraldError> {
        let mut headers = HeaderMap::new();
        if let Some(id) = id {
            headers.insert("webhook-id", id.parse().unwrap());
        }
        let (status, Json(result)) =
            ingest(&mut conn.clone(), &[7; 32], "demo", "inbox", headers, body).await?;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(result["object"], "ingest_result");
        assert_eq!(
            result["fingerprint"],
            crypto::wire_fingerprint(&crypto::fingerprint(body))
        );
        Ok(result)
    }

    #[tokio::test]
    async fn equal_bodies_with_distinct_ids_arrive_and_retries_do_not_spend_quota() {
        let server = queue::tests::start_server();
        let mut conn = server.connection().await;
        let config = auth::CustomerConfig {
            retention_days: Some(1),
            ..Default::default()
        };
        auth::store_customer_config(&mut conn, "demo", &config)
            .await
            .unwrap();
        let (left, right) = tokio::join!(
            post(&conn, Some("01"), b"yes"),
            post(&conn, Some("1"), b"yes"),
        );
        let (left, right) = (left.unwrap(), right.unwrap());
        assert_ne!(left["message_id"], right["message_id"]);
        assert_eq!(left["fingerprint"], right["fingerprint"]);
        let messages = queue::fetch(&mut conn, "demo", "inbox", 2, 60)
            .await
            .unwrap();
        assert_eq!(messages.len(), 2);
        for msg in messages {
            assert_eq!(crypto::decrypt(&[7; 32], &msg.body).unwrap(), b"yes");
            assert!(queue::ack(&mut conn, "demo", "inbox", &msg.message_id)
                .await
                .unwrap());
        }
        let marker = format!(
            "dedup:demo:inbox:id:{}",
            crypto::fingerprint(b"webhook-id:01")
        );
        let remaining = conn.pttl::<_, i64>(&marker).await.unwrap();
        assert!((86_390_000..=86_400_000).contains(&remaining));
        let (retry, other) = tokio::join!(
            post(&conn, Some("01"), b"changed"),
            post(&conn, Some("1"), b"yes"),
        );
        assert_eq!(retry.unwrap()["deduplicated"], true);
        assert_eq!(other.unwrap()["deduplicated"], true);
        assert!(conn.pttl::<_, i64>(&marker).await.unwrap() <= remaining);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 2);
        let _: () = conn.expire(&marker, 0).await.unwrap();
        assert!(post(&conn, Some("01"), b"yes").await.unwrap()["message_id"].is_string());
        assert_eq!(
            post(&conn, Some("1"), b"yes").await.unwrap()["deduplicated"],
            true
        );
        assert_eq!(queue::depth(&mut conn, "demo", "inbox").await.unwrap(), 1);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 3);
    }

    #[tokio::test]
    async fn unlisted_headers_and_json_ids_leave_the_body_rule_in_place() {
        let server = queue::tests::start_server();
        let mut conn = server.connection().await;
        let body = br#"{"webhook-id":"same","text":"yes"}"#;
        let changed = br#"{"webhook-id":"same","text":"no"}"#;
        let mut headers = HeaderMap::new();
        headers.insert("x-event-id", "unlisted".parse().unwrap());
        let (_, Json(first)) = ingest(&mut conn, &[7; 32], "demo", "inbox", headers, body)
            .await
            .unwrap();
        assert!(first["message_id"].is_string());
        assert_eq!(post(&conn, None, body).await.unwrap()["deduplicated"], true);
        assert!(post(&conn, None, changed).await.unwrap()["message_id"].is_string());
        assert!(post(&conn, Some("same"), body).await.unwrap()["message_id"].is_string());
        let marker = format!("dedup:demo:inbox:body:{}", crypto::fingerprint(body));
        let ttl = conn.ttl::<_, i64>(&marker).await.unwrap();
        assert!((1..=7 * 86400).contains(&ttl));
        let _: () = conn.expire(marker, 0).await.unwrap();
        assert!(post(&conn, None, body).await.unwrap()["message_id"].is_string());
        assert_eq!(
            post(&conn, None, changed).await.unwrap()["deduplicated"],
            true
        );
        assert_eq!(
            post(&conn, Some("same"), body).await.unwrap()["deduplicated"],
            true
        );
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 4);
    }

    #[tokio::test]
    async fn overlap_and_limits_do_not_charge_an_already_accepted_delivery() {
        let server = queue::tests::start_server();
        let mut conn = server.connection().await;
        let limits = Tier::Free.limits();
        let _: () = conn
            .set_ex("rate:demo", limits.max_messages_per_day - 1, 86400)
            .await
            .unwrap();
        let (left, right) = tokio::join!(
            post(&conn, Some("last"), b"yes"),
            post(&conn, Some("last"), b"changed"),
        );
        let results = [left.unwrap(), right.unwrap()];
        assert_eq!(
            results
                .iter()
                .filter(|r| r["message_id"].is_string())
                .count(),
            1
        );
        assert_eq!(
            results.iter().filter(|r| r["deduplicated"] == true).count(),
            1
        );
        assert_eq!(queue::depth(&mut conn, "demo", "inbox").await.unwrap(), 1);
        assert!(matches!(
            post(&conn, Some("new"), b"yes").await,
            Err(HeraldError::RateLimited)
        ));
        assert_eq!(
            conn.get::<_, u64>("rate:demo").await.unwrap(),
            limits.max_messages_per_day
        );
        let _: () = conn.del("rate:demo").await.unwrap();
        let filler: Vec<String> = (1..limits.max_queue_depth)
            .map(|i| format!("work-{i}"))
            .collect();
        let _: () = conn.lpush("queue:demo:inbox", filler).await.unwrap();
        assert!(matches!(
            post(&conn, Some("new"), b"yes").await,
            Err(HeraldError::QueueFull)
        ));
        assert_eq!(
            post(&conn, Some("last"), b"yes").await.unwrap()["deduplicated"],
            true
        );
        assert!(!conn.exists::<_, bool>("rate:demo").await.unwrap());
        let _: () = conn.lpop("queue:demo:inbox", None).await.unwrap();
        assert!(post(&conn, Some("new"), b"yes").await.unwrap()["message_id"].is_string());
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 1);
    }

    #[tokio::test]
    async fn zero_days_coalesces_only_active_contenders_and_leaves_no_identity_keys() {
        let server = queue::tests::start_server();
        let mut conn = server.connection().await;
        let config = auth::CustomerConfig {
            retention_days: Some(0),
            ..Default::default()
        };
        auth::store_customer_config(&mut conn, "demo", &config)
            .await
            .unwrap();
        for id in [Some("same"), None] {
            let (a, b) = tokio::join!(post(&conn, id, b"yes"), post(&conn, id, b"yes"));
            let (a, b) = (a.unwrap(), b.unwrap());
            assert_ne!(a["deduplicated"] == true, b["deduplicated"] == true);
            assert!(post(&conn, id, b"yes").await.unwrap()["message_id"].is_string());
            let keys: Vec<String> = conn.keys("dedup:demo:inbox*").await.unwrap();
            assert!(keys.is_empty(), "{keys:?}");
        }
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 4);
        let _: () = conn
            .set_ex("rate:demo", Tier::Free.limits().max_messages_per_day, 86400)
            .await
            .unwrap();
        assert!(matches!(
            post(&conn, Some("limited"), b"yes").await,
            Err(HeraldError::RateLimited)
        ));
        auth::store_ingest_auth(
            &mut conn,
            "demo",
            &auth::IngestAuth::Bearer {
                secret: "fixture".into(),
            },
            &[7; 32],
        )
        .await
        .unwrap();
        assert!(matches!(
            post(&conn, Some("unauthorized"), b"yes").await,
            Err(HeraldError::Unauthorized(_))
        ));
        let keys: Vec<String> = conn.keys("dedup:demo:inbox*").await.unwrap();
        assert!(keys.is_empty(), "{keys:?}");
    }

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
