use super::PollResponse;
use serde_json::{json, Value};

fn message(id: usize, body: &str, count: usize) -> Value {
    json!({
        "object": "message",
        "message_id": format!("msg_{id:064x}"),
        "fingerprint": format!("fp_{:064x}", 1000 + id),
        "body": body,
        "received_at": 1_700_000_000 + id,
        "deliver_count": count,
        "encryption": "none"
    })
}

#[test]
fn in_memory_pages() {
    let empty = serde_json::from_str::<PollResponse>(r#"{"object":"list","data":[]}"#).unwrap();
    assert!(empty.data.is_empty());
    assert_eq!((empty.has_more, empty.queue_depth), (false, 0));

    for input in [
        "[[]]",
        "[[],false,0]",
        r#"{"object":"list","queue_depth":0}"#,
        r#"{"data":null}"#,
        r#"{"data":[],"data":[]}"#,
        r#"{"data":[],"has_more":false,"has_more":true}"#,
        r#"{"data":[],"queue_depth":0,"queue_depth":1}"#,
    ] {
        let error = serde_json::from_str::<PollResponse>(input).unwrap_err();
        assert!(error.is_data(), "{input}: {error}");
    }

    for seed in 1..=10 {
        let id = seed * 10;
        let first = vec![
            message(id, "YWJj", seed),
            message(id + 1, "+/8=", 1),
            message(id + 2, "YQ==", 3),
        ];
        let second = vec![
            message(id + 3, "YWI=", 2),
            message(id + 4, "ZGVm", seed + 1),
        ];
        let positional = json!([first, true, second.len()]);
        assert!(serde_json::from_str::<PollResponse>(&positional.to_string()).is_err());

        for action in 0..50 {
            let turn = seed + action;
            let has_more = turn % 2 == 0;
            let depth = if has_more { second.len() as u64 } else { 0 };
            let mut data = if has_more {
                first.clone()
            } else {
                second.clone()
            };
            if turn % 4 >= 2 {
                data.reverse();
            }
            let wire = json!({
                "object": "list", "data": data, "has_more": has_more, "queue_depth": depth
            })
            .to_string();

            // Interrupt the read at different byte offsets, then retry the complete page.
            let cut = wire.len() * action / 50;
            let error =
                serde_json::from_reader::<_, PollResponse>(&wire.as_bytes()[..cut]).unwrap_err();
            assert!(error.is_eof(), "seed {seed}, action {action}: {error}");

            let page = serde_json::from_str::<PollResponse>(&wire).unwrap();
            assert_eq!((page.has_more, page.queue_depth), (has_more, depth));
            assert_eq!(page.data.len(), data.len());
            for (item, mut expected) in page.data.iter().zip(data) {
                // QueueMessage drops the discriminator and serializes absent options as null.
                expected.as_object_mut().unwrap().remove("object");
                expected["headers"] = Value::Null;
                expected["key_version"] = Value::Null;
                assert_eq!(serde_json::to_value(item).unwrap(), expected);
            }
        }
    }
}
