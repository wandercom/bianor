use std::collections::HashMap;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use base64::Engine as _;
use redis::AsyncCommands;
use serde::{Deserialize, Serialize};

use crate::auth::CustomerConfig;
use crate::config::TierLimits;
use crate::error::HeraldError;

/// A message stored in the queue.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Message {
    pub message_id: String,
    pub fingerprint: String,
    pub endpoint: String,
    pub headers: Option<String>,
    pub body: Vec<u8>,
    pub encryption: String,
    pub key_version: Option<String>,
    pub received_at: u128,
    pub deliver_count: u32,
}

/// Keys follow the Redis data model from the spec:
///   queue:{customer_id}:{endpoint}      - main FIFO
///   inflight:{customer_id}:{endpoint}   - popped but not ACKed
///   dead:{customer_id}:{endpoint}       - DLQ
///   meta:{message_id}                   - message metadata hash
///   dedup:{customer_id}:{endpoint}:{kind}:{digest} - expiring marker
///   rate:{customer_id}                  - rate limit counter
fn queue_key(customer_id: &str, endpoint: &str) -> String {
    format!("queue:{customer_id}:{endpoint}")
}

fn inflight_key(customer_id: &str, endpoint: &str) -> String {
    format!("inflight:{customer_id}:{endpoint}")
}

fn dead_key(customer_id: &str, endpoint: &str) -> String {
    format!("dead:{customer_id}:{endpoint}")
}

fn meta_key(message_id: &str) -> String {
    format!("meta:{message_id}")
}

fn dedup_key(customer_id: &str, endpoint: &str, fp: &str, delivery: Option<&str>) -> String {
    match delivery {
        Some(hash) => format!("dedup:{customer_id}:{endpoint}:id:{hash}"),
        None => format!("dedup:{customer_id}:{endpoint}:body:{fp}"),
    }
}

fn visibility_key(message_id: &str) -> String {
    format!("visibility:{message_id}")
}

fn rate_key(customer_id: &str) -> String {
    format!("rate:{customer_id}")
}

fn notify_channel(customer_id: &str, endpoint: &str) -> String {
    format!("notify:{customer_id}:{endpoint}")
}

/// Check if a fingerprint already exists (deduplication).
pub async fn check_dedup(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
    fp: &str,
) -> Result<bool, HeraldError> {
    let exists: bool = conn
        .exists(dedup_key(customer_id, endpoint, fp, None))
        .await?;
    Ok(exists)
}

/// Check and increment rate limit. Returns true if within limit.
pub async fn check_rate_limit(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    max_per_day: u64,
) -> Result<bool, HeraldError> {
    let key = rate_key(customer_id);
    let count: u64 = conn.incr(&key, 1u64).await?;
    if count == 1 {
        // First request today — set expiry to 24 hours
        let _: () = conn.expire(&key, 86400).await?;
    }
    Ok(count <= max_per_day)
}

/// Check queue depth against limit.
pub async fn check_queue_depth(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
    max_depth: u64,
) -> Result<bool, HeraldError> {
    let depth: u64 = conn.llen(queue_key(customer_id, endpoint)).await?;
    Ok(depth < max_depth)
}

/// Current depth of the main queue (LLEN). Used to populate `queue_depth`
/// in poll responses.
pub async fn depth(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
) -> Result<u64, HeraldError> {
    let depth: u64 = conn.llen(queue_key(customer_id, endpoint)).await?;
    Ok(depth)
}

// Join a zero-day admission on the first Redis round trip, before waiting for
// authentication. A late contender already holds the consumed token, so there
// is no need to remember which identities committed after it started.
const BEGIN_ADMISSION: &str = r#"
local config = redis.call('GET', KEYS[2]) or '{}'
if cjson.decode(config).retention_days ~= 0 then return {config, false} end
redis.call('HSETNX', KEYS[1], 'token', ARGV[1])
redis.call('HINCRBY', KEYS[1], 'active', 1)
-- Only a cancelled handler or disconnected client needs the safety timeout.
redis.call('EXPIRE', KEYS[1], 60)
return {config, redis.call('HGET', KEYS[1], 'token')}
"#;

/// One configuration snapshot determines both the queue TTL and whether
/// overlapping requests need a transient zero-retention token.
pub(crate) struct Admission {
    pub(crate) config: CustomerConfig,
    key: String,
    token: Option<String>,
}

impl Admission {
    // A failed request must not cancel another contender, including one from
    // a later generation that began after this one's token was consumed.
    pub(crate) async fn cancel(
        &self,
        conn: &mut redis::aio::MultiplexedConnection,
    ) -> Result<(), HeraldError> {
        let Some(token) = &self.token else {
            return Ok(());
        };
        const CANCEL: &str = r#"
if redis.call('HGET', KEYS[1], 'token') == ARGV[1] then
    if redis.call('HINCRBY', KEYS[1], 'active', -1) == 0 then
        redis.call('DEL', KEYS[1])
    end
end
return 1
"#;
        redis::cmd("EVAL")
            .arg(CANCEL)
            .arg(1)
            .arg(&self.key)
            .arg(token)
            .query_async::<()>(conn)
            .await?;
        Ok(())
    }
}

pub(crate) async fn begin_admission(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
    fingerprint: &str,
    delivery: Option<&str>,
) -> Result<Admission, HeraldError> {
    let marker = dedup_key(customer_id, endpoint, fingerprint, delivery);
    let key = format!("{marker}:pending");
    let (config, token): (String, Option<String>) = redis::cmd("EVAL")
        .arg(BEGIN_ADMISSION)
        .arg(2)
        .arg(&key)
        .arg(format!("config:{customer_id}"))
        .arg(uuid::Uuid::new_v4().to_string())
        .query_async(conn)
        .await?;
    let config = serde_json::from_str(&config)
        .map_err(|e| HeraldError::Internal(format!("deserialize config: {e}")))?;
    Ok(Admission { config, key, token })
}

// Any of these operations can be the last to see a legacy message before
// an older worker ACKs it. Include the same receipt logic in each atomic
// script. The original expiry bounds even an interrupted migration.
macro_rules! with_legacy_receipts {
    ($body:literal) => {
        concat!(
            r#"
local function save_receipt(legacy, id, fp, received, headers, remaining)
    local receipt = 'receipt:' .. id
    if redis.call('EXISTS', receipt) == 1 then return end
    local list = 'receipts:' .. string.sub(legacy, #'dedup:' + 1)
    redis.call('HSET', receipt, 'fingerprint', fp, 'headers', headers or '')
    if received then redis.call('HSET', receipt, 'received_at', received) end
    redis.call('PEXPIRE', receipt, remaining)
    redis.call('LPUSH', list, id)
    if redis.call('PTTL', list) < remaining then redis.call('PEXPIRE', list, remaining) end
end

local function preserve_legacy(legacy, id, meta)
    if redis.call('TTL', legacy) ~= -1 then return end
    local remaining = redis.call('PTTL', meta)
    if remaining <= 0 then return end
    local fp, received, headers = unpack(redis.call('HMGET', meta, 'fingerprint', 'received_at', 'headers'))
    if fp and received and redis.call('SISMEMBER', legacy, fp) == 1 then
        save_receipt(legacy, id, fp, received, headers, remaining)
    end
end
"#,
            $body
        )
    };
}

// Redis runs the entire admission decision without interleaving other requests.
// A retry neither refreshes the marker nor consumes another daily slot.
const ENQUEUE: &str = with_legacy_receipts!(
    r#"
local marker, rate, queue, meta, legacy = unpack(KEYS)
local ttl, daily, capacity, channel, id = unpack(ARGV, 1, 5)
local day = 86400
ttl = tonumber(ttl)
local first_field = 6
local identities = {}
if ttl > 0 and ARGV[6] == 'migration' then
    identities = cjson.decode(ARGV[7])
    first_field = 8
end
-- Keep membership intact until every receipt has been examined. Concurrent
-- legacy writers could store multiple delivery IDs for a single fingerprint.
if ttl == 0 then
    redis.call('UNLINK', legacy)
elseif redis.call('TTL', legacy) == -1 then
    local pending = {}
    local scope = string.sub(legacy, #'dedup:' + 1)
    local receipts = 'receipts:' .. scope
    local lists = {queue, 'inflight:' .. scope, 'dead:' .. scope, receipts}
    local time = redis.call('TIME')
    local now = time[1] * 1000 + math.floor(time[2] / 1000)
    -- Old ACKs erased the headers and timestamp. If the surviving charges
    -- could cover all members, protect the remainder of that window only.
    -- A read resets IDLETIME, so it can veto a stale set but never date it.
    local idle = redis.pcall('OBJECT', 'IDLETIME', legacy)
    local window_left_ms = redis.call('PTTL', rate)
    local elapsed_ms = day * 1000 - window_left_ms
    local body_window = math.min(window_left_ms, ttl * 1000 - elapsed_ms)
    local members = redis.call('SCARD', legacy)
    local undated = body_window > 0 and type(idle) == 'number' and idle < ttl
        and idle * 1000 <= elapsed_ms + 1000
        and members <= tonumber(redis.call('GET', rate) or '0')
    local dated, dated_count = {}, 0
    local function migrate(list, old_id)
        local key = (list == receipts and 'receipt:' or 'meta:') .. old_id
        local fp, received, headers = unpack(redis.call('HMGET', key, 'fingerprint', 'received_at', 'headers'))
        -- A dangling queue entry may explain an expired set member. Without
        -- its fingerprint we cannot distinguish it from an ACK.
        if not fp then undated = false; return end
        if redis.call('SISMEMBER', legacy, fp) == 0 then return end
        if undated and not dated[fp] then
            dated[fp] = true
            dated_count = dated_count + 1
        end
        local remaining = math.min(redis.call('PTTL', key), ttl * 1000)
        if received then
            local deadline = math.floor(tonumber(received) / 1000000) + ttl * 1000
            remaining = math.min(remaining, deadline - now)
        end
        if remaining <= 0 then return end

        -- Only the application can decrypt legacy headers. A consumer may
        -- delete meta before it returns, so retain the observed deadline.
        local digest = identities[old_id]
        if headers and headers ~= '' and not digest then
            pending[old_id] = headers
            if list ~= receipts then save_receipt(legacy, old_id, fp, received, headers, remaining) end
            return
        end
        -- Several accepted bodies can share one delivery ID. Preserve the
        -- latest original deadline regardless of queue or scan order.
        local suffix = digest and digest ~= '' and ':id:' .. digest or ':body:' .. fp
        local target = legacy .. suffix
        if redis.call('PTTL', target) < remaining then
            redis.call('SET', target, '1', 'PX', remaining)
        end
        if list == receipts then redis.call('DEL', key) end
    end
    for _, list in ipairs(lists) do
        for offset = 0, redis.call('LLEN', list) - 1, 256 do
            for _, old_id in ipairs(redis.call('LRANGE', list, offset, offset + 255)) do
                migrate(list, old_id)
            end
        end
    end
    if undated and dated_count < members and not next(pending) then
        -- Never give a dated or ID-bearing receipt an extra body marker.
        for offset = 1, members, 256 do
            for _, fp in ipairs(redis.call('SPOP', legacy, 256)) do
                if not dated[fp] then
                    redis.call('SET', legacy .. ':body:' .. fp, '1', 'PX', body_window, 'NX')
                end
            end
        end
    end
    if next(pending) then return 'migration:' .. cjson.encode(pending) end
    -- Do not retain the set or renew unaccounted fingerprints.
    redis.call('UNLINK', legacy)
    redis.call('UNLINK', receipts)
end
if ttl == 0 then
    first_field = 7
    -- Only the current group of contenders can commit. A consumed token
    -- stays invalid even if a later group has already come and gone.
    if redis.call('HGET', marker .. ':pending', 'token') ~= ARGV[6] then return 'duplicate' end
else
    if redis.call('EXISTS', marker) == 1 then return 'duplicate' end
end
if tonumber(redis.call('GET', rate) or '0') >= tonumber(daily) then return 'limited' end
if redis.call('LLEN', queue) >= tonumber(capacity) then return 'full' end

redis.call('HSET', meta, unpack(ARGV, first_field))
-- Keep zero-retention messages readable for immediate delivery only.
redis.call('EXPIRE', meta, math.max(1, ttl))
redis.call('LPUSH', queue, id)
if ttl == 0 then
    redis.call('DEL', marker, marker .. ':pending')
else
    redis.call('SET', marker, '1', 'EX', ttl)
end
if redis.call('INCR', rate) == 1 then redis.call('EXPIRE', rate, day) end
redis.call('PUBLISH', channel, id)
return 'queued'
"#
);

fn migration_reply(
    result: &str,
    key: &[u8; 32],
    identities: &mut HashMap<String, String>,
) -> Result<Option<String>, HeraldError> {
    let Some(json) = result.strip_prefix("migration:") else {
        return Ok(None);
    };
    let receipts: HashMap<String, String> =
        serde_json::from_str(json).map_err(|e| HeraldError::Internal(e.to_string()))?;
    // An old writer can append more receipts while we decrypt this batch.
    // The next scan still includes the messages from every previous batch.
    for (id, envelope) in receipts {
        let digest = crate::routes::ingest::legacy_delivery_digest(key, &envelope);
        identities.insert(id, digest.unwrap_or_default());
    }
    serde_json::to_string(identities)
        .map(Some)
        .map_err(|e| HeraldError::Internal(e.to_string()))
}

/// Enqueue a message. Returns true if enqueued, false if deduplicated.
pub async fn enqueue(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    msg: &Message,
    delivery: Option<&str>,
    admission: &Admission,
    service_key: &[u8; 32],
    limits: &TierLimits,
) -> Result<bool, HeraldError> {
    let dk = dedup_key(customer_id, &msg.endpoint, &msg.fingerprint, delivery);
    let qk = queue_key(customer_id, &msg.endpoint);
    let mk = meta_key(&msg.message_id);

    let body_b64 = base64::engine::general_purpose::STANDARD.encode(&msg.body);
    let headers_val = msg.headers.as_deref().unwrap_or("");
    let key_version_val = msg.key_version.as_deref().unwrap_or("");
    let nc = notify_channel(customer_id, &msg.endpoint);

    let fields: Vec<(&str, String)> = vec![
        ("fingerprint", msg.fingerprint.clone()),
        ("message_id", msg.message_id.clone()),
        ("endpoint", msg.endpoint.clone()),
        ("headers", headers_val.to_string()),
        ("body", body_b64),
        ("encryption", msg.encryption.clone()),
        ("key_version", key_version_val.to_string()),
        ("received_at", msg.received_at.to_string()),
        ("deliver_count", msg.deliver_count.to_string()),
    ];

    let retention_secs = admission
        .config
        .effective_retention_secs(limits.retention.as_secs());
    let generation = if retention_secs == 0 {
        let token = admission
            .token
            .as_deref()
            .ok_or_else(|| HeraldError::Internal("missing admission token".into()))?;
        Some(token)
    } else {
        None
    };
    let mut identities = HashMap::new();
    let mut migration: Option<String> = None;
    let result = loop {
        let mut cmd = redis::cmd("EVAL");
        cmd.arg(ENQUEUE)
            .arg(5)
            .arg(&dk)
            .arg(rate_key(customer_id))
            .arg(&qk)
            .arg(&mk)
            .arg(format!("dedup:{customer_id}:{}", msg.endpoint));
        cmd.arg(retention_secs)
            .arg(limits.max_messages_per_day)
            .arg(limits.max_queue_depth)
            .arg(&nc)
            .arg(&msg.message_id)
            .arg(generation);
        if let Some(reply) = &migration {
            cmd.arg("migration").arg(reply);
        }
        let result: String = cmd.arg(&fields).query_async(conn).await?;
        migration = migration_reply(&result, service_key, &mut identities)?;
        if migration.is_none() {
            break result;
        }
    };

    match result.as_str() {
        "duplicate" => return Ok(false),
        "limited" => return Err(HeraldError::RateLimited),
        "full" => return Err(HeraldError::QueueFull),
        "queued" => {}
        _ => return Err(HeraldError::Internal("unexpected enqueue result".into())),
    }

    tracing::info!(
        message_id = %msg.message_id,
        fingerprint = %msg.fingerprint,
        endpoint = %msg.endpoint,
        "enqueued"
    );

    Ok(true)
}

// Do not expose the in-flight ID to a NACK before the attempt is counted.
// HINCRBY would recreate an expired hash with just a delivery count.
const FETCH: &str = with_legacy_receipts!(
    r#"
local id = redis.call('RPOP', KEYS[1])
if not id then return nil end
local meta = 'meta:' .. id
if redis.call('EXISTS', meta) == 0 then return {id, {}} end
redis.call('HINCRBY', meta, 'deliver_count', 1)
redis.call('SET', 'visibility:' .. id, '1', 'EX', ARGV[1])
redis.call('LPUSH', KEYS[2], id)
preserve_legacy(KEYS[3], id, meta)
return {id, redis.call('HGETALL', meta)}
"#
);

/// Fetch messages from the queue (polling).
/// Moves messages from queue to inflight atomically.
pub async fn fetch(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
    limit: usize,
    visibility_timeout_secs: u64,
) -> Result<Vec<Message>, HeraldError> {
    let qk = queue_key(customer_id, endpoint);
    let ik = inflight_key(customer_id, endpoint);
    let legacy = format!("dedup:{customer_id}:{endpoint}");
    let mut messages = Vec::with_capacity(limit);

    for _ in 0..limit {
        let fetched: Option<(String, HashMap<String, String>)> = redis::cmd("EVAL")
            .arg(FETCH)
            .arg(3)
            .arg(&qk)
            .arg(&ik)
            .arg(&legacy)
            .arg(visibility_timeout_secs)
            .query_async(conn)
            .await?;

        let Some((msg_id, fields)) = fetched else {
            break;
        };
        if fields.is_empty() {
            tracing::warn!(message_id = %msg_id, "message metadata missing, skipping");
            continue;
        }

        let body_b64 = fields.get("body").cloned().unwrap_or_default();
        let body = base64::engine::general_purpose::STANDARD
            .decode(&body_b64)
            .unwrap_or_default();

        let headers = fields.get("headers").cloned().filter(|h| !h.is_empty());
        let key_version = fields.get("key_version").cloned().filter(|v| !v.is_empty());

        let received_at: u128 = fields
            .get("received_at")
            .and_then(|s| s.parse().ok())
            .unwrap_or(0);

        let deliver_count: u32 = fields
            .get("deliver_count")
            .and_then(|s| s.parse().ok())
            .unwrap_or(0);

        messages.push(Message {
            message_id: msg_id,
            fingerprint: fields.get("fingerprint").cloned().unwrap_or_default(),
            endpoint: endpoint.to_string(),
            headers,
            body,
            encryption: fields.get("encryption").cloned().unwrap_or_default(),
            key_version,
            received_at,
            deliver_count,
        });
    }

    tracing::info!(
        customer_id = %customer_id,
        endpoint = %endpoint,
        count = messages.len(),
        "fetched messages"
    );

    Ok(messages)
}

// An old message may be acknowledged before this endpoint's first new ingest.
// Keep only the fields needed for migration, with the original expiry.
const ACK: &str = with_legacy_receipts!(
    r#"
local inflight, meta, visibility, legacy = unpack(KEYS)
local id = ARGV[1]
if redis.call('LREM', inflight, 1, id) == 0 then return 0 end
redis.call('DEL', visibility)
preserve_legacy(legacy, id, meta)
redis.call('DEL', meta)
return 1
"#
);

/// Acknowledge a message — remove from inflight, delete metadata.
pub async fn ack(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
    message_id: &str,
) -> Result<bool, HeraldError> {
    let ik = inflight_key(customer_id, endpoint);
    let mk = meta_key(message_id);
    let vk = visibility_key(message_id);

    let removed: bool = redis::cmd("EVAL")
        .arg(ACK)
        .arg(4)
        .arg(ik)
        .arg(mk)
        .arg(vk)
        .arg(format!("dedup:{customer_id}:{endpoint}"))
        .arg(message_id)
        .query_async(conn)
        .await?;
    if !removed {
        return Ok(false);
    }

    tracing::info!(message_id = %message_id, "acknowledged");
    Ok(true)
}

// Migration scans inflight, queue and dead together. Never leave a live
// delivery outside all three lists between Redis commands.
const NACK: &str = r#"
local inflight, visibility, queue, dead, meta = unpack(KEYS)
local id, max_retries = unpack(ARGV)
local count = tonumber(redis.call('HGET', meta, 'deliver_count') or '0')
if redis.call('LREM', inflight, 1, id) == 0 then return 0 end
redis.call('DEL', visibility)
if count >= tonumber(max_retries) then
    redis.call('LPUSH', dead, id)
    return 2
end
redis.call('RPUSH', queue, id)
return 1
"#;

// A permanent NACK reaches the dead-letter threshold on any attempt.
fn move_to_dlq(permanent: bool, max_retries: u32) -> u32 {
    if permanent {
        0
    } else {
        max_retries
    }
}

/// Negative-acknowledge a message — move back to queue or to DLQ.
pub async fn nack(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    endpoint: &str,
    message_id: &str,
    permanent: bool,
    max_retries: u32,
) -> Result<bool, HeraldError> {
    let max_retries = move_to_dlq(permanent, max_retries);
    let outcome: u8 = redis::cmd("EVAL")
        .arg(NACK)
        .arg(5)
        .arg(inflight_key(customer_id, endpoint))
        .arg(visibility_key(message_id))
        .arg(queue_key(customer_id, endpoint))
        .arg(dead_key(customer_id, endpoint))
        .arg(meta_key(message_id))
        .arg(message_id)
        .arg(max_retries)
        .query_async(conn)
        .await?;

    match outcome {
        0 => return Ok(false),
        1 => tracing::info!(message_id = %message_id, "requeued"),
        2 => tracing::warn!(message_id = %message_id, "moved to DLQ"),
        _ => return Err(HeraldError::Internal("unexpected NACK result".into())),
    }
    Ok(true)
}

/// Extend visibility timeout for a message (heartbeat).
pub async fn heartbeat(
    conn: &mut redis::aio::MultiplexedConnection,
    message_id: &str,
    extend_secs: u64,
) -> Result<bool, HeraldError> {
    let vk = visibility_key(message_id);
    let exists: bool = conn.exists(&vk).await?;
    if !exists {
        return Ok(false);
    }
    let _: () = conn.expire(&vk, extend_secs as i64).await?;
    Ok(true)
}

/// Reaper: find expired visibility keys and requeue their messages.
/// This should be called periodically (e.g., every 10 seconds).
pub async fn reap_expired(
    conn: &mut redis::aio::MultiplexedConnection,
    max_retries: u32,
) -> Result<u32, HeraldError> {
    // Scan inflight:* keys for messages whose visibility key has expired
    let mut cursor: u64 = 0;
    let mut reaped: u32 = 0;

    loop {
        let (new_cursor, keys): (u64, Vec<String>) = redis::cmd("SCAN")
            .arg(cursor)
            .arg("MATCH")
            .arg("inflight:*")
            .arg("COUNT")
            .arg(100)
            .query_async(conn)
            .await?;

        for inflight_list_key in &keys {
            // Parse customer_id and endpoint from key
            let parts: Vec<&str> = inflight_list_key.splitn(3, ':').collect();
            if parts.len() != 3 {
                continue;
            }
            let customer_id = parts[1];
            let endpoint = parts[2];

            // Check each message in the inflight list
            let msg_ids: Vec<String> = conn.lrange(inflight_list_key, 0, -1).await?;
            for msg_id in &msg_ids {
                let vk = visibility_key(msg_id);
                let exists: bool = conn.exists(&vk).await?;
                if !exists {
                    // Visibility expired — nack it
                    tracing::info!(message_id = %msg_id, "visibility expired, reaping");
                    nack(conn, customer_id, endpoint, msg_id, false, max_retries).await?;
                    reaped += 1;
                }
            }
        }

        cursor = new_cursor;
        if cursor == 0 {
            break;
        }
    }

    if reaped > 0 {
        tracing::info!(reaped, "reaper cycle complete");
    }

    Ok(reaped)
}

/// Get the current time in nanoseconds since epoch.
pub fn now_nanos() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or(Duration::ZERO)
        .as_nanos()
}

/// Get the current time in seconds since epoch (Unix integer).
/// Used for wire-format timestamps; nanoseconds remain internal.
pub fn now_seconds() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// Convert the internal nanosecond timestamp to Unix integer seconds.
pub fn nanos_to_seconds(nanos: u128) -> i64 {
    (nanos / 1_000_000_000) as i64
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::process::{Child, Command};

    pub(crate) struct Server {
        child: Child,
        dir: PathBuf,
    }

    impl Drop for Server {
        fn drop(&mut self) {
            let _ = self.child.kill();
            let _ = self.child.wait();
            let socket = self.dir.join("r.sock");
            if socket.exists() {
                std::fs::remove_file(socket).unwrap();
            }
            std::fs::remove_dir(&self.dir).unwrap();
        }
    }

    impl Server {
        pub(crate) async fn connection(&self) -> redis::aio::MultiplexedConnection {
            let socket = self.dir.join("r.sock");
            let client = redis::Client::open(format!("redis+unix://{}", socket.display())).unwrap();
            client.get_multiplexed_async_connection().await.unwrap()
        }
    }

    pub(crate) fn start_server() -> Server {
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir(&dir).unwrap();
        let socket = dir.join("r.sock");
        let child = Command::new("redis-server")
            .current_dir(&dir)
            .args(["--port", "0", "--save", "", "--unixsocket", "r.sock"])
            .spawn()
            .unwrap();
        let server = Server { child, dir };
        for _ in 0..200 {
            if socket.exists() {
                return server;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("Redis socket did not appear");
    }

    async fn submit_yes(
        conn: &redis::aio::MultiplexedConnection,
        message_id: &str,
        delivery: Option<&str>,
    ) -> bool {
        let limits = crate::config::Tier::Free.limits();
        let msg = Message {
            message_id: message_id.into(),
            fingerprint: crate::crypto::fingerprint(b"yes"),
            endpoint: "inbox".into(),
            headers: None,
            body: b"yes".to_vec(),
            encryption: "none".into(),
            key_version: None,
            received_at: now_nanos(),
            deliver_count: 0,
        };
        let mut conn = conn.clone();
        let admission =
            begin_admission(&mut conn, "demo", &msg.endpoint, &msg.fingerprint, delivery)
                .await
                .unwrap();
        enqueue(
            &mut conn, "demo", &msg, delivery, &admission, &[7; 32], &limits,
        )
        .await
        .unwrap()
    }

    #[tokio::test]
    async fn cancelling_a_zero_day_request_preserves_other_contenders() {
        let server = start_server();
        let mut conn = server.connection().await;
        let _: () = conn
            .set("config:demo", r#"{"retention_days":0}"#)
            .await
            .unwrap();
        let fp = crate::crypto::fingerprint(b"yes");
        let first = begin_admission(&mut conn, "demo", "inbox", &fp, None)
            .await
            .unwrap();
        let second = begin_admission(&mut conn, "demo", "inbox", &fp, None)
            .await
            .unwrap();
        assert!(first.token.is_some());
        assert_eq!(first.token, second.token);
        first.cancel(&mut conn).await.unwrap();
        assert_eq!(
            conn.hget::<_, _, Option<String>>(&second.key, "token")
                .await
                .unwrap(),
            second.token
        );
        assert!(submit_yes(&conn, "winner", None).await);
        let next = begin_admission(&mut conn, "demo", "inbox", &fp, None)
            .await
            .unwrap();
        assert_ne!(second.token, next.token);
        second.cancel(&mut conn).await.unwrap();
        assert_eq!(
            conn.hget::<_, _, Option<String>>(&next.key, "token")
                .await
                .unwrap(),
            next.token
        );
        next.cancel(&mut conn).await.unwrap();
        assert!(!conn.exists::<_, bool>(&next.key).await.unwrap());
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 1);
    }

    #[tokio::test]
    async fn fetch_never_recreates_an_expired_message_to_count_an_attempt() {
        let server = start_server();
        let mut conn = server.connection().await;
        assert!(submit_yes(&conn, "expired", None).await);
        let _: () = conn.expire("meta:expired", 0).await.unwrap();
        assert!(fetch(&mut conn, "demo", "inbox", 1, 30)
            .await
            .unwrap()
            .is_empty());
        for key in ["meta:expired", "visibility:expired", "inflight:demo:inbox"] {
            assert!(!conn.exists::<_, bool>(key).await.unwrap());
        }
    }

    #[tokio::test]
    async fn a_nack_after_the_third_fetch_cannot_allow_a_fourth_attempt() {
        let server = start_server();
        let mut conn = server.connection().await;
        assert!(submit_yes(&conn, "work", None).await);
        for attempt in 1..=3 {
            let batch = fetch(&mut conn, "demo", "inbox", 1, 30).await.unwrap();
            assert_eq!(batch.len(), 1);
            assert_eq!(batch[0].deliver_count, attempt);
            assert_eq!(batch[0].body, b"yes");
            // The reaper and a consumer can both NACK the same delivery.
            let mut second = conn.clone();
            let (left, right) = tokio::join!(
                nack(&mut conn, "demo", "inbox", "work", false, 3),
                nack(&mut second, "demo", "inbox", "work", false, 3),
            );
            assert_ne!(left.unwrap(), right.unwrap());
            assert!(!conn.exists::<_, bool>("visibility:work").await.unwrap());
        }
        assert!(fetch(&mut conn, "demo", "inbox", 1, 30)
            .await
            .unwrap()
            .is_empty());
        assert!(submit_yes(&conn, "permanent", Some("other")).await);
        assert_eq!(
            fetch(&mut conn, "demo", "inbox", 1, 30)
                .await
                .unwrap()
                .len(),
            1
        );
        assert!(nack(&mut conn, "demo", "inbox", "permanent", true, 3)
            .await
            .unwrap());
        let dead: Vec<String> = conn.lrange("dead:demo:inbox", 0, -1).await.unwrap();
        assert_eq!(dead, ["permanent", "work"]);
        assert_eq!(depth(&mut conn, "demo", "inbox").await.unwrap(), 0);
    }

    #[tokio::test]
    async fn retry_after_pre_upgrade_ack_does_not_queue_or_charge_again() {
        let server = start_server();
        let mut conn = server.connection().await;
        let limits = crate::config::Tier::Free.limits();
        let fp = crate::crypto::fingerprint(b"yes");
        let marker = dedup_key("demo", "inbox", &fp, None);
        // The previous ACK removed the inflight entry, visibility and metadata.
        // Only the original charge and endpoint fingerprint survived.
        assert!(
            check_rate_limit(&mut conn, "demo", limits.max_messages_per_day)
                .await
                .unwrap()
        );
        let _: () = conn.sadd("dedup:demo:inbox", &fp).await.unwrap();
        let (left, right) = tokio::join!(
            submit_yes(&conn, "left", None),
            submit_yes(&conn, "right", None)
        );
        assert_eq!((left, right), (false, false));
        assert_eq!(depth(&mut conn, "demo", "inbox").await.unwrap(), 0);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 1);
        assert!(!conn.exists::<_, bool>("meta:left").await.unwrap());
        assert!(!conn.exists::<_, bool>("meta:right").await.unwrap());
        assert!(!conn.exists::<_, bool>("dedup:demo:inbox").await.unwrap());
        let remaining = conn.pttl::<_, u64>(&marker).await.unwrap();
        assert!((1..=limits.retention.as_secs() * 1000).contains(&remaining));
        // Make any renewal observable even if both requests run in one millisecond.
        let _: () = conn.expire(&marker, 60).await.unwrap();
        assert!(!submit_yes(&conn, "retry", None).await);
        let after_retry = conn.pttl::<_, u64>(&marker).await.unwrap();
        assert!((1..=60_000).contains(&after_retry));
        assert!(after_retry <= remaining);
        let digest = crate::crypto::fingerprint(b"webhook-id:new");
        assert!(submit_yes(&conn, "distinct", Some(&digest)).await);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 2);
        let _: () = conn.expire(&marker, 0).await.unwrap();
        assert!(submit_yes(&conn, "fresh", None).await);
        assert!(!submit_yes(&conn, "fresh-retry", None).await);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 3);
    }

    // Give the legacy set a known idle time without sleeping for days.
    async fn restore_legacy_body(conn: &mut redis::aio::MultiplexedConnection, age: u64) {
        let legacy = "dedup:demo:inbox";
        let _: () = conn
            .sadd(legacy, crate::crypto::fingerprint(b"yes"))
            .await
            .unwrap();
        let data: Vec<u8> = redis::cmd("DUMP")
            .arg(legacy)
            .query_async(conn)
            .await
            .unwrap();
        redis::cmd("RESTORE")
            .arg(legacy)
            .arg(0)
            .arg(data)
            .arg("REPLACE")
            .arg("IDLETIME")
            .arg(age)
            .query_async::<()>(conn)
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn another_delivery_migrates_the_ack_with_only_its_remaining_lifetime() {
        let server = start_server();
        let mut conn = server.connection().await;
        let retention = crate::config::Tier::Free.limits().retention.as_secs();
        let marker = dedup_key("demo", "inbox", &crate::crypto::fingerprint(b"yes"), None);
        // The account's first charge predates this endpoint's delivery by an hour.
        let _: () = conn.set_ex("rate:demo", 2, 86400 - 7200).await.unwrap();
        restore_legacy_body(&mut conn, 3600).await;
        // The receipt, not the set's last read, establishes the deadline.
        let received = now_nanos() - 3600 * 1_000_000_000;
        let _: () = conn
            .hset_multiple(
                "meta:old",
                &[
                    ("fingerprint", crate::crypto::fingerprint(b"yes")),
                    ("received_at", received.to_string()),
                ],
            )
            .await
            .unwrap();
        let _: () = conn
            .expire("meta:old", (retention - 3600) as i64)
            .await
            .unwrap();
        let _: () = conn.lpush("inflight:demo:inbox", "old").await.unwrap();
        assert!(ack(&mut conn, "demo", "inbox", "old").await.unwrap());
        let other = crate::crypto::fingerprint(b"webhook-id:other");
        assert!(submit_yes(&conn, "other", Some(&other)).await);
        assert!(!submit_yes(&conn, "delayed", None).await);
        let remaining = conn.ttl::<_, u64>(&marker).await.unwrap();
        assert!((retention - 3602..=retention - 3600).contains(&remaining));
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 3);
    }

    #[tokio::test]
    async fn an_undated_ack_cannot_turn_a_read_into_a_week_of_retention() {
        let server = start_server();
        let mut conn = server.connection().await;
        let marker = dedup_key("demo", "inbox", &crate::crypto::fingerprint(b"yes"), None);
        let _: () = conn.set_ex("rate:demo", 2, 86400 - 7200).await.unwrap();
        restore_legacy_body(&mut conn, 3600).await;
        let before = conn.pttl::<_, i64>("rate:demo").await.unwrap();
        let other = crate::crypto::fingerprint(b"webhook-id:other");
        assert!(submit_yes(&conn, "other", Some(&other)).await);
        assert!(!submit_yes(&conn, "delayed", None).await);
        let remaining = conn.pttl::<_, i64>(&marker).await.unwrap();
        let after = conn.pttl::<_, i64>("rate:demo").await.unwrap();
        assert!((after..=before).contains(&remaining));
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 3);
    }

    #[tokio::test]
    async fn unrelated_charge_cannot_revive_an_expired_legacy_body() {
        let server = start_server();
        let mut conn = server.connection().await;
        let retention = crate::config::Tier::Free.limits().retention.as_secs();
        let _: () = conn.set_ex("rate:demo", 1, 86400).await.unwrap();
        restore_legacy_body(&mut conn, retention + 1).await;
        assert!(submit_yes(&conn, "after-expiry", None).await);
        assert!(!submit_yes(&conn, "after-expiry-copy", None).await);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 2);
    }

    async fn old_writer(conn: &mut redis::aio::MultiplexedConnection, id: &str, body: &str) {
        let fp = crate::crypto::fingerprint(body.as_bytes());
        let headers = serde_json::json!({"webhook-id": id}).to_string();
        let envelope = base64::engine::general_purpose::STANDARD
            .encode(crate::crypto::encrypt(&[7; 32], headers.as_bytes()).unwrap());
        assert!(check_rate_limit(conn, "demo", 100).await.unwrap());
        let _: () = redis::pipe()
            .atomic()
            .sadd("dedup:demo:inbox", &fp)
            .hset_multiple(
                meta_key(id),
                &[
                    ("fingerprint", fp),
                    ("headers", envelope),
                    (
                        "body",
                        base64::engine::general_purpose::STANDARD.encode(body),
                    ),
                    ("encryption", "none".to_owned()),
                    ("deliver_count", "0".to_owned()),
                    ("received_at", now_nanos().to_string()),
                ],
            )
            .expire(meta_key(id), 3600)
            .lpush("queue:demo:inbox", id)
            .query_async(conn)
            .await
            .unwrap();
    }

    async fn migration_step(
        conn: &mut redis::aio::MultiplexedConnection,
        reply: Option<&str>,
    ) -> String {
        let mut cmd = redis::cmd("EVAL");
        cmd.arg(ENQUEUE)
            .arg(5)
            .arg(dedup_key(
                "demo",
                "inbox",
                "",
                Some(&crate::crypto::fingerprint(b"webhook-id:first")),
            ))
            .arg("rate:demo")
            .arg("queue:demo:inbox")
            .arg("meta:retry")
            .arg("dedup:demo:inbox")
            .arg(86400)
            .arg(100)
            .arg(100)
            .arg("notify")
            .arg("retry");
        if let Some(reply) = reply {
            cmd.arg("migration").arg(reply);
        }
        cmd.arg("fingerprint")
            .arg(crate::crypto::fingerprint(b"yes"))
            .query_async(conn)
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn a_writer_between_migration_scans_does_not_restart_the_first_lookup() {
        let server = start_server();
        let mut conn = server.connection().await;
        old_writer(&mut conn, "first", "yes").await;
        let first = migration_step(&mut conn, None).await;
        let mut identities = HashMap::new();
        let reply = migration_reply(&first, &[7; 32], &mut identities)
            .unwrap()
            .unwrap();
        old_writer(&mut conn, "second", "no").await;
        let second = migration_step(&mut conn, Some(&reply)).await;
        let reply = migration_reply(&second, &[7; 32], &mut identities)
            .unwrap()
            .unwrap();
        assert_eq!(migration_step(&mut conn, Some(&reply)).await, "duplicate");
        let other = crate::crypto::fingerprint(b"webhook-id:second");
        assert!(!submit_yes(&conn, "other-retry", Some(&other)).await);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 2);
        assert_eq!(depth(&mut conn, "demo", "inbox").await.unwrap(), 2);
        assert!(!conn.exists::<_, bool>("dedup:demo:inbox").await.unwrap());
    }

    #[tokio::test]
    async fn a_fetch_preserves_the_id_if_an_old_worker_handles_the_ack() {
        let server = start_server();
        let mut conn = server.connection().await;
        old_writer(&mut conn, "first", "yes").await;
        let fetched = fetch(&mut conn, "demo", "inbox", 1, 60).await.unwrap();
        assert_eq!(fetched[0].body, b"yes");
        // These are the three writes made by the previous ACK implementation.
        let _: () = conn.lrem("inflight:demo:inbox", 1, "first").await.unwrap();
        let _: () = conn.del("visibility:first").await.unwrap();
        let _: () = conn.del("meta:first").await.unwrap();
        let digest = crate::crypto::fingerprint(b"webhook-id:first");
        assert!(!submit_yes(&conn, "old-retry", Some(&digest)).await);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 1);
        assert_eq!(depth(&mut conn, "demo", "inbox").await.unwrap(), 0);
        let marker = dedup_key("demo", "inbox", "", Some(&digest));
        assert!((1..=3600).contains(&conn.ttl::<_, i64>(&marker).await.unwrap()));
        assert!(!conn.exists::<_, bool>("receipt:first").await.unwrap());
        assert!(!conn.exists::<_, bool>("receipts:demo:inbox").await.unwrap());
        let other = crate::crypto::fingerprint(b"webhook-id:other");
        assert!(submit_yes(&conn, "other", Some(&other)).await);
    }

    #[tokio::test]
    async fn an_old_ack_during_header_decryption_cannot_erase_the_observed_id() {
        let server = start_server();
        let mut conn = server.connection().await;
        old_writer(&mut conn, "first", "yes").await;
        let result = migration_step(&mut conn, None).await;
        let reply = migration_reply(&result, &[7; 32], &mut HashMap::new())
            .unwrap()
            .unwrap();
        // An old consumer fetches and acknowledges before the digest comes back.
        let _: () = conn.rpop("queue:demo:inbox", None).await.unwrap();
        let _: () = conn.del("meta:first").await.unwrap();
        assert_eq!(migration_step(&mut conn, Some(&reply)).await, "duplicate");
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 1);
        assert_eq!(depth(&mut conn, "demo", "inbox").await.unwrap(), 0);
        let other = crate::crypto::fingerprint(b"webhook-id:another");
        assert!(submit_yes(&conn, "another", Some(&other)).await);
    }

    #[tokio::test]
    async fn two_recently_acknowledged_bodies_do_not_spend_two_more_slots() {
        let server = start_server();
        let mut conn = server.connection().await;
        let yes = crate::crypto::fingerprint(b"yes");
        let no = crate::crypto::fingerprint(b"no");
        let _: () = conn.set_ex("rate:demo", 2, 86400).await.unwrap();
        let _: () = conn.sadd("dedup:demo:inbox", &[&yes, &no]).await.unwrap();
        assert!(!submit_yes(&conn, "retry", None).await);
        for fp in [&yes, &no] {
            assert!(check_dedup(&mut conn, "demo", "inbox", fp).await.unwrap());
        }
        let _: () = conn
            .del(dedup_key("demo", "inbox", &yes, None))
            .await
            .unwrap();
        assert!(submit_yes(&conn, "fresh", None).await);
        assert!(check_dedup(&mut conn, "demo", "inbox", &no).await.unwrap());
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 3);
    }

    #[tokio::test]
    async fn a_live_legacy_id_does_not_displace_acknowledged_body_markers() {
        let server = start_server();
        let mut conn = server.connection().await;
        let yes = crate::crypto::fingerprint(b"yes");
        let no = crate::crypto::fingerprint(b"no");
        let _: () = conn.set_ex("rate:demo", 2, 86400).await.unwrap();
        let _: () = conn.sadd("dedup:demo:inbox", &[&yes, &no]).await.unwrap();
        old_writer(&mut conn, "live", "waiting").await;
        assert!(!submit_yes(&conn, "retry", None).await);
        assert!(check_dedup(&mut conn, "demo", "inbox", &no).await.unwrap());
        let live = crate::crypto::fingerprint(b"webhook-id:live");
        assert!(!submit_yes(&conn, "id-retry", Some(&live)).await);
        let waiting = crate::crypto::fingerprint(b"waiting");
        assert!(!check_dedup(&mut conn, "demo", "inbox", &waiting)
            .await
            .unwrap());
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 3);
        assert_eq!(depth(&mut conn, "demo", "inbox").await.unwrap(), 1);
    }

    #[tokio::test]
    async fn reading_an_old_fingerprint_cannot_restart_one_day_of_retention() {
        let server = start_server();
        let mut conn = server.connection().await;
        let fp = crate::crypto::fingerprint(b"yes");
        let marker = dedup_key("demo", "inbox", &fp, None);
        // First request opened the daily window. A legacy retry charged again
        // and touched the set two seconds before that window ends.
        let _: () = conn.set_ex("rate:demo", 1, 2).await.unwrap();
        restore_legacy_body(&mut conn, 86400 - 2).await;
        let _: () = conn.incr("rate:demo", 1).await.unwrap();
        assert!(conn
            .sismember::<_, _, bool>("dedup:demo:inbox", &fp)
            .await
            .unwrap());
        let _: () = conn
            .set("config:demo", r#"{"retention_days":1}"#)
            .await
            .unwrap();
        assert!(!submit_yes(&conn, "retry", None).await);
        let remaining = conn.pttl::<_, i64>(&marker).await.unwrap();
        assert!((1..=2000).contains(&remaining), "remaining ms: {remaining}");
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 2);
        tokio::time::sleep(Duration::from_millis(remaining as u64 + 20)).await;
        assert!(submit_yes(&conn, "after-expiry", None).await);
        assert!(!submit_yes(&conn, "after-expiry-retry", None).await);
        assert_eq!(conn.get::<_, u64>("rate:demo").await.unwrap(), 1);
    }

    #[test]
    fn admission_respects_retention_and_legacy_fingerprints() {
        let server = start_server();
        let run = |args: &[&str]| {
            let output = Command::new("redis-cli")
                .current_dir(&server.dir)
                .args(["-s", "r.sock", "--raw"])
                .args(args)
                .output()
                .unwrap();
            assert!(output.status.success());
            String::from_utf8(output.stdout).unwrap().trim().to_owned()
        };
        let submit = |id: &str, kind: &str, ttl: &str, generation: &str| {
            let marker = format!("dedup:a:in:{kind}");
            let meta = format!("meta:{id}");
            let mut args = vec![
                "EVAL",
                ENQUEUE,
                "5",
                &marker,
                "rate:a",
                "queue:a:in",
                &meta,
                "dedup:a:in",
                ttl,
                "100",
                "100",
                "notify",
                id,
            ];
            if ttl == "0" {
                args.push(generation);
            }
            let fields_at = args.len();
            args.extend(["fingerprint", "fp", "body", "yes"]);
            let result = run(&args);
            if let Some(reply) = migration_reply(&result, &[7; 32], &mut HashMap::new()).unwrap() {
                args.splice(fields_at..fields_at, ["migration", reply.as_str()]);
                return run(&args);
            }
            result
        };
        run(&["SET", "config:a", r#"{"retention_days":0}"#]);
        let snapshot = |kind: &str| {
            run(&[
                "EVAL",
                BEGIN_ADMISSION,
                "2",
                &format!("dedup:a:in:{kind}:pending"),
                "config:a",
                &uuid::Uuid::new_v4().to_string(),
            ])
            .split_once('\n')
            .unwrap()
            .1
            .to_owned()
        };
        let admit = |id: &str, kind: &str, ttl: &str| {
            let token = if ttl == "0" {
                snapshot(kind)
            } else {
                String::new()
            };
            submit(id, kind, ttl, &token)
        };
        let send = |id: &str| admit(id, "id:one", "1");
        std::thread::scope(|scope| {
            let first = scope.spawn(|| send("m1"));
            let mut results = [send("m2"), first.join().unwrap()];
            results.sort();
            assert_eq!(results, ["duplicate", "queued"]);
        });
        assert_eq!(run(&["GET", "rate:a"]), "1");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "1");
        let id = run(&["LINDEX", "queue:a:in", "0"]);
        assert_eq!(run(&["HGET", &format!("meta:{id}"), "body"]), "yes");
        std::thread::sleep(Duration::from_millis(1100));
        assert_eq!(send("m3"), "queued");

        for kind in ["id:immediate", "body:immediate"] {
            assert_eq!(admit("first", kind, "0"), "queued");
            assert_eq!(run(&["EXISTS", &format!("dedup:a:in:{kind}")]), "0");
            assert_eq!(run(&["KEYS", &format!("dedup:a:in:{kind}:*")]), "");
            assert_eq!(admit("next", kind, "0"), "queued");
        }

        // The second handler starts before the first commits, but finishes
        // authenticating only after the first handler has consumed its token.
        for kind in ["id:late", "body:late"] {
            run(&["DEL", "queue:a:in", "rate:a"]);
            let first = snapshot(kind);
            let started = snapshot(kind);
            assert_eq!(started, first);
            assert_eq!(submit("winner", kind, "0", &first), "queued");
            assert_eq!(run(&["KEYS", &format!("dedup:a:in:{kind}*")]), "");
            assert_eq!(submit("late", kind, "0", &started), "duplicate");
            assert_eq!(run(&["LLEN", "queue:a:in"]), "1");
            assert_eq!(run(&["GET", "rate:a"]), "1");
            assert_eq!(admit("fresh", kind, "0"), "queued");
        }

        // A stalled contender must not become a new delivery after one second.
        let kind = "id:delayed";
        run(&["DEL", "queue:a:in", "rate:a"]);
        let early = snapshot(kind);
        let delayed = snapshot(kind);
        assert!(!early.is_empty());
        assert_eq!(early, delayed);
        assert_eq!(submit("early", kind, "0", &early), "queued");
        std::thread::sleep(Duration::from_millis(1150));
        assert_eq!(submit("delayed", kind, "0", &delayed), "duplicate");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "1");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        assert_eq!(run(&["KEYS", "dedup:a:in:id:delayed*"]), "");
        let later = snapshot(kind);
        assert_ne!(later, delayed);
        assert_eq!(submit("stale", kind, "0", &delayed), "duplicate");
        assert_eq!(submit("later", kind, "0", &later), "queued");

        for kind in ["id:zero", "body:fp"] {
            run(&["DEL", "queue:a:in", "rate:a"]);
            // Both requests start before either commits.
            let left = snapshot(kind);
            let right = snapshot(kind);
            std::thread::scope(|scope| {
                let first = scope.spawn(|| submit("left", kind, "0", &left));
                let mut results = [submit("right", kind, "0", &right), first.join().unwrap()];
                results.sort();
                assert_eq!(results, ["duplicate", "queued"]);
            });
            assert_eq!(run(&["LLEN", "queue:a:in"]), "1");
            assert_eq!(run(&["GET", "rate:a"]), "1");
            std::thread::sleep(Duration::from_millis(1100));
            assert_eq!(run(&["EXISTS", &format!("dedup:a:in:{kind}")]), "0");
            assert_eq!(admit(&format!("{kind}-2"), kind, "0"), "queued");
            assert_eq!(run(&["HGET", &format!("meta:{kind}-2"), "body"]), "yes");
        }

        // Expired metadata leaves a dangling list entry and a permanent set member.
        run(&["DEL", "queue:a:in", "rate:a"]);
        run(&["SADD", "dedup:a:in", "fp"]);
        run(&["LPUSH", "queue:a:in", "missing"]);
        assert_eq!(admit("missing-copy", "body:fp", "86400"), "queued");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        assert_eq!(admit("missing-retry", "body:fp", "86400"), "duplicate");
        run(&["EXPIRE", "dedup:a:in:body:fp", "0"]);
        run(&["DEL", "rate:a"]);
        assert_eq!(admit("replacement", "body:fp", "86400"), "queued");
        assert_eq!(admit("replacement-copy", "body:fp", "86400"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        run(&["DEL", "queue:a:in", "dedup:a:in:body:fp"]);

        // A persistent set alone cannot establish that a receipt is still current.
        std::thread::sleep(Duration::from_millis(1100));
        run(&["SADD", "dedup:a:in", "fp"]);
        run(&["LPUSH", "queue:a:in", "expired"]);
        // A longer former retention policy may leave metadata past today's cutoff.
        let old_time = (now_nanos() - 30 * 86400 * 1_000_000_000u128).to_string();
        run(&[
            "HSET",
            "meta:stale",
            "fingerprint",
            "fp",
            "received_at",
            &old_time,
        ]);
        run(&["EXPIRE", "meta:stale", "86400"]);
        run(&["LPUSH", "queue:a:in", "stale"]);
        assert_eq!(admit("fresh", "body:fp", "604800"), "queued");
        assert_eq!(admit("fresh-copy", "body:fp", "604800"), "duplicate");
        run(&["DEL", "dedup:a:in:body:fp", "dedup:a:in"]);

        // Recreate the persistent fingerprint set and queue left by the old writer.
        run(&["DEL", "queue:a:in", "rate:a"]);
        run(&["SADD", "dedup:a:in", "fp"]);
        run(&["HSET", "meta:old", "fingerprint", "fp", "body", "yes"]);
        run(&["EXPIRE", "meta:old", "3600"]);
        run(&["LPUSH", "queue:a:in", "old"]);
        run(&["SET", "rate:a", "1", "EX", "86400"]);
        assert_eq!(admit("retry", "body:fp", "86400"), "duplicate");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "1");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        let migrated = "dedup:a:in:body:fp";
        assert!((1..=3600).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        assert_eq!(admit("distinct", "id:new", "86400"), "queued");
        run(&["EXPIRE", migrated, "10"]);
        assert_eq!(admit("retry2", "body:fp", "86400"), "duplicate");
        assert!((1..=10).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        run(&["EXPIRE", migrated, "0"]);
        assert_eq!(admit("again", "body:fp", "86400"), "queued");
        // Recover the delivery identity from the old encrypted header envelope.
        run(&["DEL", "queue:a:in", migrated]);
        let encrypted = crate::crypto::encrypt(&[7; 32], br#"{"webhook-id":"42"}"#).unwrap();
        let envelope = base64::engine::general_purpose::STANDARD.encode(encrypted);
        // The old writer allowed different bodies with one delivery ID.
        // An older queued receipt is scanned before a newer in-flight one.
        let shared = format!("id:{}", crate::crypto::fingerprint(b"webhook-id:42"));
        for (id, list, age) in [
            ("early", "queue:a:in", 3500u128),
            ("late", "inflight:a:in", 60),
        ] {
            let meta = format!("meta:{id}");
            let received = now_nanos() - age * 1_000_000_000;
            run(&["SADD", "dedup:a:in", id]);
            run(&[
                "HSET",
                &meta,
                "fingerprint",
                id,
                "headers",
                &envelope,
                "received_at",
                &received.to_string(),
            ]);
            run(&["EXPIRE", &meta, &(3600 - age).to_string()]);
            run(&["LPUSH", list, id]);
        }
        run(&["SET", "rate:a", "2", "EX", "86400"]);
        assert_eq!(admit("shared-retry", &shared, "3600"), "duplicate");
        let marker = format!("dedup:a:in:{shared}");
        let lifetime = run(&["TTL", &marker]).parse::<i64>().unwrap();
        assert!(
            (3500..=3540).contains(&lifetime),
            "remaining TTL {lifetime}"
        );
        assert_eq!(run(&["GET", "rate:a"]), "2");
        run(&["DEL", "queue:a:in", "inflight:a:in", &marker]);

        // Two old writers could both pass SISMEMBER before either ran SADD.
        let other = crate::crypto::encrypt(&[7; 32], br#"{"webhook-id":"43"}"#).unwrap();
        let other = base64::engine::general_purpose::STANDARD.encode(other);
        run(&["SADD", "dedup:a:in", "fp"]);
        for (id, headers) in [("left", &envelope), ("right", &other)] {
            let meta = format!("meta:{id}");
            run(&[
                "HSET",
                &meta,
                "fingerprint",
                "fp",
                "headers",
                headers,
                "received_at",
                &now_nanos().to_string(),
                "body",
                "yes",
            ]);
            run(&["EXPIRE", &meta, "3600"]);
            run(&["LPUSH", "queue:a:in", id]);
        }
        run(&["SET", "rate:a", "2", "EX", "86400"]);
        for value in ["42", "43"] {
            let digest = crate::crypto::fingerprint(format!("webhook-id:{value}").as_bytes());
            let kind = format!("id:{digest}");
            assert_eq!(admit("race-retry", &kind, "86400"), "duplicate");
            run(&["DEL", &format!("dedup:a:in:{kind}")]);
        }
        assert_eq!(run(&["GET", "rate:a"]), "2");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "2");
        run(&["DEL", "queue:a:in"]);

        run(&["SADD", "dedup:a:in", "fp"]);
        run(&[
            "HSET",
            "meta:original",
            "fingerprint",
            "fp",
            "headers",
            &envelope,
            "received_at",
            &now_nanos().to_string(),
            "body",
            "yes",
        ]);
        run(&["EXPIRE", "meta:original", "3600"]);
        run(&["LPUSH", "queue:a:in", "original"]);
        run(&["SET", "rate:a", "1", "EX", "86400"]);
        let kind = format!("id:{}", crate::crypto::fingerprint(b"webhook-id:42"));
        std::thread::scope(|scope| {
            let other = scope.spawn(|| admit("copy1", &kind, "86400"));
            assert_eq!(admit("copy2", &kind, "86400"), "duplicate");
            assert_eq!(other.join().unwrap(), "duplicate");
        });
        assert_eq!(run(&["LLEN", "queue:a:in"]), "1");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        let old_marker = format!("dedup:a:in:{kind}");
        assert!((1..=3600).contains(&run(&["TTL", &old_marker]).parse::<i64>().unwrap()));
        // A new first value is independent of the value in the old map.
        assert_eq!(admit("repeated", "id:first", "86400"), "queued");
        assert_eq!(admit("single", "id:first", "86400"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "2");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "2");
        assert!(
            (3601..=86400).contains(&run(&["TTL", "dedup:a:in:id:first"]).parse::<i64>().unwrap())
        );
        assert!((1..=3600).contains(&run(&["TTL", &old_marker]).parse::<i64>().unwrap()));
        assert_eq!(admit("other-id", "id:other", "86400"), "queued");

        // ACK before the first new enqueue must preserve the old receipt's deadline.
        run(&["DEL", "queue:a:in", migrated, &old_marker]);
        run(&["SADD", "dedup:a:in", "fp"]);
        run(&["LPUSH", "inflight:a:in", "original"]);
        assert_eq!(
            run(&[
                "EVAL",
                ACK,
                "4",
                "inflight:a:in",
                "meta:original",
                "visibility:original",
                "dedup:a:in",
                "original"
            ]),
            "1"
        );
        assert_eq!(run(&["EXISTS", "meta:original"]), "0");
        assert_eq!(run(&["HEXISTS", "receipt:original", "body"]), "0");
        run(&["SET", "rate:a", "1", "EX", "60"]);
        assert_eq!(admit("ack-id-retry", &kind, "86400"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        assert!((1..=3600).contains(&run(&["TTL", &old_marker]).parse::<i64>().unwrap()));
        assert_eq!(run(&["EXISTS", "receipt:original", "receipts:a:in"]), "0");

        // An undated set cannot restart retention on the first request.
        run(&["SADD", "dedup:a:in", "fp", "other"]);
        assert_eq!(admit("ack-retry", "body:fp", "1"), "queued");
        assert_eq!(admit("ack-retry-copy", "body:fp", "1"), "duplicate");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "ack-retry");
        assert_eq!(run(&["GET", "rate:a"]), "2");
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        run(&["SET", "rate:a", "1", "EX", "60"]);
        assert_eq!(admit("ack-first", "id:retry", "604800"), "queued");
        assert_eq!(admit("ack-second", "id:another", "604800"), "queued");
        assert_eq!(admit("ack-copy", "id:retry", "604800"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "3");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "ack-first");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "ack-second");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "0");
        assert_eq!(
            run(&[
                "EVAL",
                ENQUEUE,
                "5",
                "dedup:a:in:body:new",
                "rate:a",
                "queue:a:in",
                "meta:unrelated",
                "dedup:a:in",
                "30",
                "100",
                "100",
                "notify",
                "unrelated",
                "fingerprint",
                "new",
                "body",
                "no",
            ]),
            "queued"
        );
        assert_eq!(run(&["RPOP", "queue:a:in"]), "unrelated");
        assert_eq!(run(&["GET", "rate:a"]), "4");
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        std::thread::sleep(Duration::from_millis(1100));
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        assert_eq!(run(&["EXISTS", "dedup:a:in:body:new"]), "1");
        run(&["SET", "rate:a", "1", "EX", "60"]);
        assert_eq!(admit("fresh", "body:fp", "30"), "queued");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "fresh");
        run(&["DEL", "meta:fresh"]);
        assert_eq!(run(&["GET", "rate:a"]), "2");
        assert_eq!(admit("old-ack-copy", "body:fp", "30"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "2");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "0");
        assert!((1..=30).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        run(&["EXPIRE", migrated, "0"]);
        assert_eq!(admit("old-ack-new", "body:fp", "30"), "queued");

        // After migration, distinct IDs with identical bodies are independent.
        run(&["DEL", "queue:a:in", migrated]);
        run(&["SET", "rate:a", "1", "EX", "86400"]);
        for kind in ["id:first-new", "id:second-new"] {
            assert_eq!(admit(kind, kind, "604800"), "queued");
            assert_eq!(admit(&format!("{kind}-retry"), kind, "604800"), "duplicate");
        }
        assert_eq!(run(&["GET", "rate:a"]), "3");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "2");
        assert_eq!(run(&["EXISTS", "dedup:a:in", "dedup:a:in:ack:fp"]), "0");

        // Only a new ID-less delivery can create the body marker.
        assert_eq!(run(&["TTL", migrated]), "-2");
        assert_eq!(admit("new-body", "body:fp", "86400"), "queued");
        assert_eq!(admit("new-body-copy", "body:fp", "86400"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "4");
        assert!((1..=86400).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        run(&["DEL", migrated]);

        // An empty queue and an undated set give no evidence of a live receipt.
        run(&["DEL", "queue:a:in", "rate:a"]);
        run(&["SADD", "dedup:a:in", "fp"]);
        assert_eq!(run(&["GET", "rate:a"]), "");
        assert_eq!(admit("undated", "body:fp", "604800"), "queued");
        assert_eq!(admit("undated-copy", "body:fp", "604800"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "1");
        assert_eq!(run(&["EXISTS", "dedup:a:in", "dedup:a:in:ack:fp"]), "0");

        // ACK both new receipts. Their separate markers still reject retries.
        assert_eq!(run(&["RPOP", "queue:a:in"]), "undated");
        run(&["DEL", "meta:undated"]);
        assert_eq!(admit("with-id", "id:lost", "604800"), "queued");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "with-id");
        run(&["DEL", "meta:with-id"]);
        assert_eq!(admit("ack-copy-id", "id:lost", "604800"), "duplicate");
        assert_eq!(admit("ack-copy-body", "body:fp", "604800"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "2");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "0");
        assert_eq!(
            run(&["EXISTS", "meta:ack-copy-id", "meta:ack-copy-body"]),
            "0"
        );
        let receipt = "dedup:a:in:id:lost";
        assert!((1..=604800).contains(&run(&["TTL", receipt]).parse::<i64>().unwrap()));
        run(&["EXPIRE", receipt, "10"]);
        assert_eq!(admit("ack-copy-again", "id:lost", "604800"), "duplicate");
        assert!((1..=10).contains(&run(&["TTL", receipt]).parse::<i64>().unwrap()));
        run(&["EXPIRE", receipt, "0"]);
        assert_eq!(admit("still-live", "body:fp", "604800"), "duplicate");
        run(&["EXPIRE", migrated, "0"]);
        // After expiry, admit once and ACK, then check both retries
        // against the replacement's independently expiring marker.
        assert_eq!(admit("replacement-ack", "body:fp", "604800"), "queued");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "replacement-ack");
        run(&["DEL", "meta:replacement-ack"]);
        assert_eq!(admit("legacy-retry", "body:fp", "604800"), "duplicate");
        assert_eq!(run(&["GET", "rate:a"]), "3");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "0");
        assert_eq!(run(&["EXISTS", "meta:legacy-retry"]), "0");
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        assert!((1..=604800).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        run(&["EXPIRE", migrated, "10"]);
        assert_eq!(admit("legacy-retry2", "body:fp", "604800"), "duplicate");
        assert!((1..=10).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        run(&["EXPIRE", migrated, "0"]);
        assert_eq!(admit("after-legacy-ack", "body:fp", "604800"), "queued");
        assert_eq!(run(&["GET", "rate:a"]), "4");
        assert_eq!(run(&["EXISTS", "dedup:a:in"]), "0");
        assert_eq!(run(&["RPOP", "queue:a:in"]), "after-legacy-ack");
        run(&["DEL", "meta:after-legacy-ack"]);
        assert_eq!(admit("ack-retry", "body:fp", "604800"), "duplicate");
        assert_eq!(run(&["LLEN", "queue:a:in"]), "0");
        assert_eq!(run(&["GET", "rate:a"]), "4");
        assert!((1..=604800).contains(&run(&["TTL", migrated]).parse::<i64>().unwrap()));
        run(&["EXPIRE", migrated, "0"]);
        assert_eq!(admit("ack-again", "body:fp", "604800"), "queued");

        // Race the first post-upgrade retry against each NACK destination.
        for (limit, destination, outcome) in [("3", "queue:a:in", "1"), ("0", "dead:a:in", "2")] {
            run(&["FLUSHDB"]);
            run(&["SET", "rate:a", "1"]);
            run(&["SADD", "dedup:a:in", "fp"]);
            run(&["LPUSH", "inflight:a:in", "old"]);
            run(&["SET", "visibility:old", "1"]);
            run(&[
                "HSET",
                "meta:old",
                "fingerprint",
                "fp",
                "received_at",
                &now_nanos().to_string(),
            ]);
            run(&["EXPIRE", "meta:old", "60"]);
            let nack = || {
                run(&[
                    "EVAL",
                    NACK,
                    "5",
                    "inflight:a:in",
                    "visibility:old",
                    "queue:a:in",
                    "dead:a:in",
                    "meta:old",
                    "old",
                    limit,
                ])
            };
            std::thread::scope(|scope| {
                let moving = scope.spawn(nack);
                assert_eq!(admit("retry", "body:fp", "60"), "duplicate");
                assert_eq!(moving.join().unwrap(), outcome);
            });
            assert_eq!(nack(), "0");
            assert_eq!(run(&["LRANGE", destination, "0", "-1"]), "old");
            assert_eq!(run(&["EXISTS", "visibility:old", "meta:retry"]), "0");
            assert_eq!(run(&["GET", "rate:a"]), "1");
        }
    }

    #[test]
    fn markers_separate_accounts_endpoints_and_identity_sources() {
        let marker = dedup_key("a", "in", "yes", Some("one"));
        assert_eq!(marker, dedup_key("a", "in", "no", Some("one")));
        assert_ne!(marker, dedup_key("a", "in", "yes", Some("two")));
        assert_ne!(marker, dedup_key("b", "in", "yes", Some("one")));
        assert_ne!(marker, dedup_key("a", "out", "yes", Some("one")));
        assert_ne!(marker, dedup_key("a", "in", "one", None));
        assert_ne!(
            dedup_key("a", "in", "yes", None),
            dedup_key("a", "in", "no", None)
        );
    }
}
