use super::*;
use std::sync::Mutex;
use tokio::sync::Notify;
use tokio::time::timeout;

#[derive(Debug, PartialEq)]
enum Event {
    Poll(String, usize, u64),
    Sleep(Duration),
    Start(String),
    Ack(String, String),
    Nack(String, String, bool),
}

use Event::*;

#[derive(Default)]
struct Script {
    replies: Mutex<VecDeque<Result<&'static str, CliError>>>,
    events: Mutex<Vec<Event>>,
    tick: Notify,
    release: Notify,
    changed: Notify,
}

impl Script {
    fn record(&self, event: Event) {
        self.events.lock().unwrap().push(event);
        self.changed.notify_one();
    }

    async fn expect(&self, expected: &[Event]) {
        timeout(Duration::from_secs(2), async {
            while self.events.lock().unwrap().len() < expected.len() {
                self.changed.notified().await;
            }
        })
        .await
        .expect("timed out waiting for poller events");
        assert_eq!(std::mem::take(&mut *self.events.lock().unwrap()), expected);
    }
}

impl PollClient for Arc<Script> {
    async fn poll(
        &self,
        endpoint: &str,
        limit: usize,
        visibility: u64,
    ) -> Result<Vec<QueueMessage>, CliError> {
        self.record(Poll(endpoint.into(), limit, visibility));
        let id = self
            .replies
            .lock()
            .unwrap()
            .pop_front()
            .expect("unexpected poll")?;
        Ok(vec![QueueMessage {
            message_id: id.into(),
            fingerprint: "fake".into(),
            body: String::new(),
            headers: None,
            received_at: 0,
            deliver_count: 1,
            encryption: "none".into(),
            key_version: None,
        }])
    }

    fn worker(&self) -> impl Worker + Send + 'static {
        self.clone()
    }

    async fn sleep(&self, interval: Duration) {
        self.record(Sleep(interval));
        self.tick.notified().await;
    }
}

impl Worker for Arc<Script> {
    async fn handle(
        &self,
        _: &Handler,
        msg: &QueueMessage,
    ) -> Result<handler::HandlerResult, CliError> {
        self.record(Start(msg.message_id.clone()));
        match msg.message_id.as_str() {
            "held" => self.release.notified().await,
            "error" => return Err(CliError::Handler("fake failure".into())),
            _ => {}
        }
        Ok(handler::HandlerResult {
            success: matches!(msg.message_id.as_str(), "held" | "ok"),
            permanent_failure: msg.message_id == "permanent",
            stdout: String::new(),
        })
    }

    async fn ack(&self, endpoint: &str, id: &str) -> Result<(), CliError> {
        self.record(Ack(endpoint.into(), id.into()));
        Ok(())
    }

    async fn nack(&self, endpoint: &str, id: &str, permanent: bool) -> Result<(), CliError> {
        self.record(Nack(endpoint.into(), id.into(), permanent));
        Ok(())
    }
}

fn config(policy: FailureAction) -> Config {
    serde_json::from_value(serde_json::json!({
        "server": "", "api_key": "", "poll_interval": "7s", "max_concurrent": 1,
        "handlers": {"inbox": {"command": "unused", "on_failure": policy}}
    }))
    .unwrap()
}

fn poll() -> Event {
    Poll("inbox".into(), 1, 300)
}

fn delay() -> Event {
    Sleep(Duration::from_secs(7))
}

// Drive only the poll loop to its next wait. Spawned handlers run when we
// yield to the current-thread runtime in expect().
macro_rules! cycle {
    ($loop:ident) => {
        assert!(
            futures_util::poll!($loop.as_mut()).is_pending(),
            "poll loop exited"
        )
    };
}

#[tokio::test]
async fn reports_handler_outcomes_and_execution_errors() {
    use FailureAction::*;
    for (id, policy, expected) in [
        ("ok", NackPermanent, None),
        ("retry", NackPermanent, Some(false)),
        ("permanent", Nack, Some(true)),
        ("error", Nack, Some(false)),
        ("error", NackPermanent, Some(true)),
    ] {
        let cfg = config(policy);
        let client = Arc::new(Script::default());
        client.replies.lock().unwrap().push_back(Ok(id));
        let mut running = std::pin::pin!(run_loop(&cfg, &client, std::iter::repeat(()).take(3)));
        cycle!(running);
        let report = match expected {
            None => Ack("inbox".into(), id.into()),
            Some(permanent) => Event::Nack("inbox".into(), id.into(), permanent),
        };
        client
            .expect(&[poll(), delay(), Start(id.into()), report])
            .await;
    }
}

#[tokio::test]
async fn capacity_is_held_until_completion_and_then_reused() {
    let cfg = config(FailureAction::Nack);
    let client = Arc::new(Script::default());
    client
        .replies
        .lock()
        .unwrap()
        .extend([Ok("held"), Ok("ok")]);
    let mut running = std::pin::pin!(run_loop(&cfg, &client, std::iter::repeat(()).take(3)));
    cycle!(running);
    client
        .expect(&[poll(), delay(), Start("held".into())])
        .await;

    client.tick.notify_one();
    cycle!(running);
    client.expect(&[delay()]).await;
    client.release.notify_one();
    client.expect(&[Ack("inbox".into(), "held".into())]).await;

    client.tick.notify_one();
    cycle!(running);
    client
        .expect(&[
            poll(),
            delay(),
            Start("ok".into()),
            Ack("inbox".into(), "ok".into()),
        ])
        .await;
}

#[tokio::test]
async fn poll_error_is_logged_and_retried_after_interval() {
    let logs = Arc::new(Mutex::new(Vec::new()));
    let writer = logs.clone();
    let subscriber = tracing_subscriber::fmt()
        .without_time()
        .with_ansi(false)
        .with_max_level(tracing::Level::ERROR)
        .with_writer(move || LogBuffer(writer.clone()))
        .finish();
    let _guard = tracing::subscriber::set_default(subscriber);
    let cfg = config(FailureAction::Nack);
    let client = Arc::new(Script::default());
    client
        .replies
        .lock()
        .unwrap()
        .extend([Err(CliError::Http("offline".into())), Ok("ok")]);
    let mut running = std::pin::pin!(run_loop(&cfg, &client, std::iter::repeat(()).take(3)));
    cycle!(running);
    client.expect(&[poll(), delay()]).await;
    let output = String::from_utf8(logs.lock().unwrap().clone()).unwrap();
    for field in ["poll failed", "endpoint=inbox", "error=http error: offline"] {
        assert!(output.contains(field), "{output}");
    }

    client.tick.notify_one();
    cycle!(running);
    client
        .expect(&[
            poll(),
            delay(),
            Start("ok".into()),
            Ack("inbox".into(), "ok".into()),
        ])
        .await;
}

struct LogBuffer(Arc<Mutex<Vec<u8>>>);

impl std::io::Write for LogBuffer {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}
