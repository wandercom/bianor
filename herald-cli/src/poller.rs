use std::collections::VecDeque;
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

    let mut endpoints = config.handlers.iter().collect();
    loop {
        for ((endpoint, handler_config), permit) in poll_cycle(&mut endpoints, &semaphore) {
            let messages = match client.poll(endpoint, 1, 300).await {
                Ok(msgs) => msgs,
                Err(e) => {
                    tracing::error!(endpoint = %endpoint, error = %e, "poll failed");
                    drop(permit);
                    continue;
                }
            };

            for msg in messages {
                let handler_cfg = handler_config.clone();
                let client_base = client.base_url().to_string();
                let client_key = client.api_key().to_string();
                let endpoint = endpoint.clone();
                let permit = permit;

                tokio::spawn(async move {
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
                            if let Err(e) =
                                ack_client.nack(&endpoint, &msg.message_id, permanent).await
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

                    drop(permit);
                });

                // Only one permit was acquired above; break to re-check on next cycle
                break;
            }
        }

        tokio::time::sleep(poll_interval).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
