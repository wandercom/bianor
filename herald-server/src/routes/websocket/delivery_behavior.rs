use super::{crypto, delivery_frame, queue};
use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde_json::{json, Value};

const KEY: [u8; 32] = [7; 32];
const RAW_ID: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

fn encrypted_headers(bytes: &[u8]) -> String {
    STANDARD.encode(crypto::encrypt(&KEY, bytes).unwrap())
}

fn service_message() -> queue::Message {
    queue::Message {
        message_id: RAW_ID.into(),
        fingerprint: crypto::fingerprint(b"hello"),
        endpoint: "sample".into(),
        headers: Some(encrypted_headers(br#"{"x-event":"created"}"#)),
        body: crypto::encrypt(&KEY, b"hello").unwrap(),
        encryption: "service".into(),
        key_version: None,
        received_at: 1_700_000_123_987_654_321,
        deliver_count: 3,
    }
}

fn serialized_delivery(msg: &queue::Message, include_headers: bool) -> Value {
    let frame = delivery_frame(&KEY, msg, None, include_headers).unwrap();
    serde_json::to_value(frame).unwrap()
}

#[test]
fn delivery_preserves_metadata_and_respects_header_access() {
    let msg = service_message();
    let mut expected = json!({
        "type": "message",
        "message_id": format!("msg_{RAW_ID}"),
        "received_at": 1_700_000_123,
        "deliver_count": 3,
        "body": "aGVsbG8="
    });
    assert_eq!(serialized_delivery(&msg, false), expected);

    expected["headers"] = json!({"x-event": "created"});
    assert_eq!(serialized_delivery(&msg, true), expected);
}

#[test]
fn missing_or_unreadable_headers_are_omitted_without_losing_the_body() {
    let mut msg = service_message();
    for headers in [
        None,
        Some("!!!".into()),
        Some(STANDARD.encode(b"invalid ciphertext")),
        Some(encrypted_headers(b"\xff")),
        Some(encrypted_headers(b"{")),
    ] {
        msg.headers = headers;
        let frame = serialized_delivery(&msg, true);
        assert_eq!(frame["body"], "aGVsbG8=");
        assert!(frame.get("headers").is_none(), "{frame}");
    }
}

#[test]
fn damaged_service_body_suppresses_delivery() {
    let mut msg = service_message();
    *msg.body.last_mut().unwrap() ^= 1;
    assert!(delivery_frame(&KEY, &msg, None, true).is_none());
}

#[test]
fn empty_plaintext_is_delivered_only_when_explicitly_stored() {
    let msg = queue::Message {
        encryption: "none".into(),
        body: Vec::new(),
        fingerprint: crypto::fingerprint(b""),
        headers: None,
        ..service_message()
    };
    // Invalid Base64 and missing storage both yield empty bytes in the queue.
    assert!(delivery_frame(&KEY, &msg, Some("!!!"), false).is_none());
    assert!(delivery_frame(&KEY, &msg, None, false).is_none());

    let frame = delivery_frame(&KEY, &msg, Some(""), false).unwrap();
    let json = serde_json::to_value(frame).unwrap();
    assert_eq!(json["type"], "message");
    assert_eq!(json["body"], "");
}
