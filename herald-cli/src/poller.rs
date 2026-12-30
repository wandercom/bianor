use std::collections::VecDeque;
use std::future::Future;
use std::sync::Arc;

use tokio::sync::{OwnedSemaphorePermit, Semaphore};

use crate::client::HeraldClient;
use crate::config::{parse_duration, Config, FailureAction};
use crate::error::CliError;
use crate::handler;

// Visit each endpoint at most once. Leave the next endpoint at the front
// when all permits are in use, even across multiple saturated cycles.
fn poll_cycle<'a, T: Copy + 'a>(
    endpoints: &'a mut VecDeque<T>,
    semaphore: &'a Arc<Semaphore>,
) -> impl Iterator<Item = (T, OwnedSemaphorePermit)> + 'a {
    (0..endpoints.len()).map_while(move |_| {
        let Ok(permit) = semaphore.clone().try_acquire_owned() else {
            tracing::debug!("max concurrent handlers reached, pausing poll cycle");
            return None;
        };
        let endpoint = endpoints[0];
        endpoints.rotate_left(1);
        Some((endpoint, permit))
    })
}

/// Run the poll loop — periodically fetch messages and dispatch to handlers.
pub async fn run(config: &Config, client: &HeraldClient) -> Result<(), CliError> {
    let poll_interval = parse_duration(&config.poll_interval);
    let semaphore = Arc::new(Semaphore::new(config.max_concurrent));

    tracing::info!(
        interval = ?poll_interval,
        max_concurrent = config.max_concurrent,
        endpoints = config.handlers.len(),
        "starting poll loop"
    );

    poll_loop(
        config.handlers.iter().collect::<VecDeque<_>>(),
        semaphore,
        |(endpoint, handler_config)| async move {
            let messages = match client.poll(endpoint, 1, 300).await {
                Ok(msgs) => msgs,
                Err(e) => {
                    tracing::error!(endpoint = %endpoint, error = %e, "poll failed");
                    return None;
                }
            };

            let msg = messages.into_iter().next()?;
            let handler_cfg = handler_config.clone();
            let client_base = client.base_url().to_string();
            let client_key = client.api_key().to_string();
            let endpoint = endpoint.clone();
            Some(async move {
                let result = handler::run_handler(&handler_cfg, &msg).await;
                let ack_client = HeraldClient::new(&client_base, &client_key);

                match result {
                    Ok(hr) if hr.success => {
                        if let Err(e) = ack_client.ack(&endpoint, &msg.message_id).await {
                            tracing::error!(
                                message_id = %msg.message_id,
                                error = %e,
                                "ACK failed"
                            );
                        } else {
                            tracing::info!(message_id = %msg.message_id, "ACKed");
                        }
                    }
                    Ok(hr) => {
                        let permanent = hr.permanent_failure;
                        if let Err(e) = ack_client.nack(&endpoint, &msg.message_id, permanent).await
                        {
                            tracing::error!(
                                message_id = %msg.message_id,
                                error = %e,
                                "NACK failed"
                            );
                        } else {
                            tracing::warn!(
                                message_id = %msg.message_id,
                                permanent,
                                "NACKed"
                            );
                        }
                    }
                    Err(e) => {
                        tracing::error!(
                            message_id = %msg.message_id,
                            error = %e,
                            "handler error"
                        );
                        let permanent = handler_cfg.on_failure == FailureAction::NackPermanent;
                        let _ = ack_client.nack(&endpoint, &msg.message_id, permanent).await;
                    }
                }
            })
        },
        || tokio::time::sleep(poll_interval),
    )
    .await
}

async fn poll_loop<T, P, H, S>(
    mut endpoints: VecDeque<T>,
    semaphore: Arc<Semaphore>,
    mut poll: impl FnMut(T) -> P,
    mut pause: impl FnMut() -> S,
) -> Result<(), CliError>
where
    T: Copy,
    P: Future<Output = Option<H>>,
    H: Future<Output = ()> + Send + 'static,
    S: Future<Output = ()>,
{
    loop {
        for (endpoint, permit) in poll_cycle(&mut endpoints, &semaphore) {
            if let Some(handler) = poll(endpoint).await {
                tokio::spawn(async move {
                    handler.await;
                    drop(permit);
                });
            }
        }
        pause().await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn poll_loop_preserves_turns_and_holds_capacity_during_dispatch() {
        let semaphore = Arc::new(Semaphore::new(1));
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let mut pending = true;
        let polling = poll_loop(
            VecDeque::from(["busy", "occasional"]),
            semaphore.clone(),
            |endpoint| {
                let has_message = endpoint == "busy" || std::mem::take(&mut pending);
                let tx = tx.clone();
                let capacity = semaphore.clone();
                std::future::ready(has_message.then_some(async move {
                    tx.send((endpoint, capacity.available_permits())).unwrap();
                }))
            },
            tokio::task::yield_now,
        );
        tokio::pin!(polling);

        // Drive one cycle at a time. Once the lone message is gone, the
        // empty queue must let the busy endpoint run in the same cycle.
        for expected in ["busy", "occasional", "busy", "busy"] {
            assert!(futures_util::poll!(&mut polling).is_pending());
            assert_eq!(semaphore.available_permits(), 0);
            assert!(futures_util::poll!(&mut polling).is_pending());
            assert_eq!(rx.recv().await, Some((expected, 0)));
            drop(semaphore.acquire().await.unwrap());
            assert!(rx.is_empty());
        }
    }

    #[test]
    fn busy_endpoints_alternate_even_after_a_saturated_cycle() {
        let mut endpoints = VecDeque::from(["a", "b"]);
        let semaphore = Arc::new(Semaphore::new(1));

        for expected in ["a", "b", "a", "b"] {
            let running: Vec<_> = poll_cycle(&mut endpoints, &semaphore).collect();
            assert_eq!(running.len(), 1);
            assert_eq!(running[0].0, expected);
            assert!(poll_cycle(&mut endpoints, &semaphore).next().is_none());
        }
    }

    #[test]
    fn lone_message_gets_a_turn_and_empty_queue_releases_capacity() {
        let mut endpoints = VecDeque::from(["busy", "occasional"]);
        let semaphore = Arc::new(Semaphore::new(1));
        let mut pending = true;
        let mut dispatched = Vec::new();

        for _ in 0..4 {
            let mut running = Vec::new();
            for (endpoint, permit) in poll_cycle(&mut endpoints, &semaphore) {
                if endpoint == "occasional" && !std::mem::take(&mut pending) {
                    continue;
                }
                dispatched.push(endpoint);
                running.push(permit);
            }
            assert_eq!(running.len(), 1);
        }
        assert_eq!(dispatched, ["busy", "occasional", "busy", "busy"]);
    }

    #[test]
    fn empty_queues_are_polled_once_per_cycle() {
        let mut endpoints = VecDeque::from(["a", "b", "c"]);
        let semaphore = Arc::new(Semaphore::new(1));
        let visited: Vec<_> = poll_cycle(&mut endpoints, &semaphore)
            .map(|(endpoint, _)| endpoint)
            .collect();
        assert_eq!(visited, ["a", "b", "c"]);
    }
}
