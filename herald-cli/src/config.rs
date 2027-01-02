use std::collections::{hash_map::Entry, HashMap};
use std::fmt;
use std::path::PathBuf;

use serde::{de, Deserialize, Serialize};
use tokio::sync::Semaphore;

#[derive(Debug, Deserialize, Serialize)]
#[serde(try_from = "RawConfig")]
pub struct Config {
    pub server: String,
    pub api_key: String,
    pub connection: ConnectionMode,
    pub poll_interval: String,
    pub max_concurrent: usize,
    pub handlers: HashMap<String, Handler>,
}

#[derive(Deserialize)]
struct RawConfig {
    server: String,
    api_key: String,

    #[serde(default = "default_connection")]
    connection: ConnectionMode,

    #[serde(default = "default_poll_interval")]
    poll_interval: String,

    #[serde(default = "default_max_concurrent")]
    max_concurrent: usize,

    #[serde(default, deserialize_with = "deserialize_handlers")]
    handlers: HashMap<String, Handler>,
}

fn deserialize_handlers<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<HashMap<String, Handler>, D::Error> {
    struct HandlersVisitor;

    impl<'de> de::Visitor<'de> for HandlersVisitor {
        type Value = HashMap<String, Handler>;

        fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
            formatter.write_str("a map")
        }

        fn visit_map<M: de::MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
            let mut handlers = HashMap::new();
            while let Some(id) = map.next_key::<String>()? {
                match handlers.entry(id) {
                    Entry::Vacant(entry) => {
                        entry.insert(map.next_value()?);
                    }
                    Entry::Occupied(entry) => {
                        return Err(de::Error::custom(format_args!(
                            "duplicate entry with key {:?}",
                            entry.key()
                        )));
                    }
                }
            }
            Ok(handlers)
        }
    }

    deserializer.deserialize_map(HandlersVisitor)
}

impl TryFrom<RawConfig> for Config {
    type Error = String;

    fn try_from(raw: RawConfig) -> Result<Self, Self::Error> {
        if raw.connection == ConnectionMode::Poll {
            if !(1..=Semaphore::MAX_PERMITS).contains(&raw.max_concurrent) {
                return Err(format!(
                    "invalid max_concurrent: {} (expected 1 to {})",
                    raw.max_concurrent,
                    Semaphore::MAX_PERMITS
                ));
            }
            validate_duration(&raw.poll_interval, "poll_interval")?;
        }
        Ok(Self {
            server: raw.server,
            api_key: raw.api_key,
            connection: raw.connection,
            poll_interval: raw.poll_interval,
            max_concurrent: raw.max_concurrent,
            handlers: raw.handlers,
        })
    }
}

#[derive(Debug, Deserialize, Serialize, Clone, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum ConnectionMode {
    Poll,
    Websocket,
}

fn default_connection() -> ConnectionMode {
    ConnectionMode::Poll
}

fn default_poll_interval() -> String {
    "10s".to_string()
}

fn default_max_concurrent() -> usize {
    3
}

#[derive(Debug, Deserialize, Serialize, Clone)]
pub struct Handler {
    pub command: String,

    #[serde(default)]
    pub args: Vec<String>,

    /// Template for stdin. Supports {{.body}}, {{.headers}}, {{.message_id}},
    /// {{.endpoint}}, {{.received_at}}.
    pub prompt_template: Option<String>,

    /// What to pipe to stdin: "body", "prompt" (rendered template), or "none"
    #[serde(default = "default_stdin")]
    pub stdin: StdinMode,

    #[serde(default = "default_timeout", deserialize_with = "deserialize_timeout")]
    pub timeout: String,

    #[serde(default = "default_on_failure")]
    pub on_failure: FailureAction,

    #[serde(default)]
    pub env: HashMap<String, String>,

    #[serde(default)]
    pub hooks: Hooks,
}

#[derive(Debug, Deserialize, Serialize, Clone, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum StdinMode {
    Body,
    Prompt,
    None,
}

fn default_stdin() -> StdinMode {
    StdinMode::Body
}

#[derive(Debug, Deserialize, Serialize, Clone, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum FailureAction {
    Nack,
    NackPermanent,
}

fn default_on_failure() -> FailureAction {
    FailureAction::Nack
}

fn default_timeout() -> String {
    "300s".to_string()
}

#[derive(Debug, Default, Deserialize, Serialize, Clone)]
pub struct Hooks {
    pub pre: Option<HookConfig>,
    pub post: Option<HookConfig>,
}

#[derive(Debug, Deserialize, Serialize, Clone)]
pub struct HookConfig {
    pub command: String,

    #[serde(default)]
    pub args: Vec<String>,

    /// What to pipe to the hook's stdin: "body", "payload" (alias), "summary" (handler stdout)
    #[serde(default = "default_hook_stdin")]
    pub stdin: HookStdinMode,
}

#[derive(Debug, Deserialize, Serialize, Clone, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum HookStdinMode {
    Body,
    Payload,
    Summary,
    None,
}

fn default_hook_stdin() -> HookStdinMode {
    HookStdinMode::Body
}

fn duration_parts(s: &str) -> (&str, u64) {
    let s = s.trim();
    if let Some(secs) = s.strip_suffix('s') {
        (secs, 1)
    } else if let Some(mins) = s.strip_suffix('m') {
        (mins, 60)
    } else if let Some(hours) = s.strip_suffix('h') {
        (hours, 3600)
    } else {
        (s, 1)
    }
}

fn deserialize_timeout<'de, D: serde::Deserializer<'de>>(de: D) -> Result<String, D::Error> {
    let value = String::deserialize(de)?;
    validate_duration(&value, "timeout").map_err(serde::de::Error::custom)?;
    Ok(value)
}

fn validate_duration(value: &str, field: &str) -> Result<(), String> {
    let (amount, multiplier) = duration_parts(value);
    amount
        .parse::<u64>()
        .ok()
        .and_then(|n| n.checked_mul(multiplier))
        .filter(|&seconds| seconds > 0)
        .ok_or_else(|| {
            format!(
                "invalid {field} {value:?}, expected a positive integer optionally followed by s, m or h"
            )
        })?;
    Ok(())
}

/// Parse a duration string like "10s", "5m", "1h"
pub fn parse_duration(s: &str) -> std::time::Duration {
    let (amount, multiplier) = duration_parts(s);
    let fallback = if multiplier == 1 { 10 } else { 1 };
    std::time::Duration::from_secs(amount.parse::<u64>().unwrap_or(fallback) * multiplier)
}

impl Config {
    pub fn load(path: &PathBuf) -> Result<Self, Box<dyn std::error::Error>> {
        let content = std::fs::read_to_string(path)?;
        let config: Config = serde_yaml::from_str(&content)?;
        Ok(config)
    }

    pub fn default_path() -> PathBuf {
        dirs::config_dir()
            .unwrap_or_else(|| PathBuf::from("."))
            .join("herald")
            .join("config.yaml")
    }
}

#[cfg(test)]
mod handler_id_orders;

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_CONFIG: &str =
        "server: http://local.invalid\napi_key: fake\nhandlers:\n  sample:\n    command: echo\n";

    #[test]
    fn rejects_invalid_concurrency_limits() {
        for value in [0, Semaphore::MAX_PERMITS + 1] {
            let yaml = format!("{SAMPLE_CONFIG}max_concurrent: {value}");
            let error = serde_yaml::from_str::<Config>(&yaml)
                .unwrap_err()
                .to_string();
            assert!(error.contains("max_concurrent"), "{error}");
        }
    }

    #[test]
    fn websocket_ignores_invalid_concurrency_limits() {
        for value in [0, Semaphore::MAX_PERMITS + 1] {
            let yaml = format!("{SAMPLE_CONFIG}connection: websocket\nmax_concurrent: {value}");
            let config: Config = serde_yaml::from_str(&yaml).unwrap();
            assert_eq!(config.connection, ConnectionMode::Websocket);
            assert_eq!(config.max_concurrent, value);
        }
    }

    #[test]
    fn accepts_concurrency_bounds_and_defaults_to_three() {
        for value in [1, Semaphore::MAX_PERMITS] {
            let yaml = format!("{SAMPLE_CONFIG}max_concurrent: {value}");
            let config: Config = serde_yaml::from_str(&yaml).unwrap();
            assert_eq!(config.max_concurrent, value);
        }
        let config: Config = serde_yaml::from_str(SAMPLE_CONFIG).unwrap();
        assert_eq!(config.max_concurrent, 3);
    }

    #[test]
    fn rejects_invalid_poll_intervals() {
        for value in ["500ms", "18446744073709551615h", "18446744073709551616"] {
            let yaml = format!("{SAMPLE_CONFIG}poll_interval: {value}");
            let error = serde_yaml::from_str::<Config>(&yaml)
                .unwrap_err()
                .to_string();
            assert!(error.contains("invalid poll_interval"), "{error}");
            assert!(error.contains(value), "{error}");
        }
    }

    #[test]
    fn websocket_ignores_invalid_poll_intervals() {
        for value in ["500ms", "18446744073709551615h"] {
            let yaml = format!("{SAMPLE_CONFIG}poll_interval: {value}\nconnection: websocket");
            let config: Config = serde_yaml::from_str(&yaml).unwrap();
            assert_eq!(config.connection, ConnectionMode::Websocket);
            assert_eq!(config.poll_interval, value);
        }
    }

    #[test]
    fn accepts_valid_and_omitted_poll_intervals() {
        for (setting, seconds) in [
            ("poll_interval: 30s", 30),
            ("poll_interval: 5m", 300),
            ("poll_interval: 1h", 3600),
            ("poll_interval: 60", 60),
            ("", 10),
        ] {
            let config: Config =
                serde_yaml::from_str(&format!("{SAMPLE_CONFIG}{setting}")).unwrap();
            assert_eq!(parse_duration(&config.poll_interval).as_secs(), seconds);
        }
    }

    #[test]
    fn test_parse_duration_seconds() {
        assert_eq!(parse_duration("30s"), std::time::Duration::from_secs(30));
    }

    #[test]
    fn test_parse_duration_minutes() {
        assert_eq!(parse_duration("5m"), std::time::Duration::from_secs(300));
    }

    #[test]
    fn test_parse_duration_hours() {
        assert_eq!(parse_duration("1h"), std::time::Duration::from_secs(3600));
    }

    #[test]
    fn test_parse_duration_bare_number() {
        assert_eq!(parse_duration("60"), std::time::Duration::from_secs(60));
    }

    #[test]
    fn rejects_invalid_handler_timeout() {
        for value in ["500ms", "1.5m", "h", "18446744073709551615h"] {
            let yaml = format!("command: echo\ntimeout: {value}");
            let error = serde_yaml::from_str::<Handler>(&yaml)
                .unwrap_err()
                .to_string();
            assert!(error.contains("invalid timeout"), "{error}");
            assert!(error.contains(value), "{error}");
        }
    }

    #[test]
    fn handler_timeout_defaults_to_300_seconds() {
        let handler: Handler = serde_yaml::from_str("command: echo").unwrap();
        assert_eq!(
            parse_duration(&handler.timeout),
            std::time::Duration::from_secs(300)
        );
    }

    #[test]
    fn test_parse_config() {
        let yaml = r#"
server: https://proxy.herald.tools
api_key: hrl_sk_test
connection: websocket
max_concurrent: 5
handlers:
  github:
    command: claude
    args: ["-p"]
    prompt_template: "Handle: {{.body}}"
    stdin: prompt
    timeout: 60s
    on_failure: nack_permanent
    hooks:
      pre:
        command: kin
        args: ["compact-hook"]
        stdin: body
"#;
        let config: Config = serde_yaml::from_str(yaml).unwrap();
        assert_eq!(config.server, "https://proxy.herald.tools");
        assert_eq!(config.connection, ConnectionMode::Websocket);
        assert_eq!(config.max_concurrent, 5);

        let handler = config.handlers.get("github").unwrap();
        assert_eq!(handler.command, "claude");
        assert_eq!(handler.stdin, StdinMode::Prompt);
        assert_eq!(handler.on_failure, FailureAction::NackPermanent);
        assert!(handler.hooks.pre.is_some());
        assert_kin_hook(handler.hooks.pre.as_ref().unwrap(), HookStdinMode::Body);
    }

    fn assert_kin_hook(hook: &HookConfig, stdin: HookStdinMode) {
        assert_eq!(hook.command, "kin");
        assert_eq!(hook.args, ["compact-hook"]);
        assert_eq!(hook.stdin, stdin);
    }

    #[test]
    fn documented_kindex_hooks() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap();
        // Cargo packages contain only the CLI crate, without the workspace docs.
        if !root.join("herald-cli/Cargo.toml").is_file() {
            return;
        }
        for (file, expected_post) in [("README.md", 0), ("SPEC.md", 1)] {
            let doc = std::fs::read_to_string(root.join(file)).unwrap();
            assert_documented_hooks(&doc, expected_post);
            assert_documented_hooks(
                &format!("```yaml\nexample: true\n```\n{doc}"),
                expected_post,
            );
            let lf = doc.replace("\r\n", "\n");
            assert_documented_hooks(&lf.replace('\n', "\r\n"), expected_post);
            assert_documented_hooks(
                &lf.replace("handlers:", "handlers: # routes"),
                expected_post,
            );
        }
    }

    fn assert_documented_hooks(doc: &str, expected_post: usize) {
        let mut pre_count = 0;
        let mut post_count = 0;
        let mut lines = doc.lines();
        while let Some(line) = lines.next() {
            if line.trim() != "```yaml" {
                continue;
            }
            let yaml = lines
                .by_ref()
                .take_while(|line| line.trim() != "```")
                .collect::<Vec<_>>()
                .join("\n");
            if yaml.lines().next() != Some("# ~/.config/herald/config.yaml") {
                continue;
            }
            let config: Config = serde_yaml::from_str(&yaml).unwrap();
            if expected_post == 1 {
                let demo = &config.handlers["sanitized-demo"];
                assert!(demo.hooks.pre.is_some() && demo.hooks.post.is_some());
            }
            for handler in config.handlers.values() {
                if let Some(pre) = &handler.hooks.pre {
                    assert_kin_hook(pre, HookStdinMode::Body);
                    pre_count += 1;
                }
                if let Some(post) = &handler.hooks.post {
                    assert!(handler.hooks.pre.is_some());
                    assert_kin_hook(post, HookStdinMode::Summary);
                    post_count += 1;
                }
            }
        }
        assert_eq!(pre_count, 1);
        assert_eq!(post_count, expected_post);
    }
}
