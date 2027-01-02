use std::env::VarError;

use rand::RngCore;

#[derive(Debug, Clone)]
pub struct Config {
    pub redis_url: String,
    pub listen_addr: String,
    pub service_encryption_key: [u8; 32],
    /// If set, POST /register requires this as a Bearer token.
    /// Unset = open registration (hosted service behavior).
    pub register_secret: Option<String>,
}

/// What every account gets. Nothing stored with an account, sent by it or set for
/// it changes these, except that it may ask for a shorter retention.
pub const MAX_MESSAGES_PER_DAY: u64 = 1_000;
/// Messages waiting in one endpoint's queue.
pub const MAX_QUEUE_DEPTH: u64 = 1_000;
pub const MAX_PAYLOAD_BYTES: usize = 256 * 1024;
pub const MAX_RETENTION_SECS: u64 = 7 * 24 * 3600;

impl Config {
    pub fn from_env() -> Self {
        let redis_url =
            std::env::var("HERALD_REDIS_URL").unwrap_or_else(|_| "redis://127.0.0.1/".to_string());
        let listen_addr =
            std::env::var("HERALD_LISTEN_ADDR").unwrap_or_else(|_| "0.0.0.0:8080".to_string());

        const INVALID_KEY: &str =
            "HERALD_ENCRYPTION_KEY must be exactly 32 bytes (64 hex characters)";
        let mut service_encryption_key = [0u8; 32];
        match std::env::var("HERALD_ENCRYPTION_KEY") {
            Ok(key_hex) => hex::decode_to_slice(key_hex, &mut service_encryption_key)
                .unwrap_or_else(|_| panic!("{INVALID_KEY}")),
            Err(VarError::NotUnicode(_)) => panic!("{INVALID_KEY}"),
            Err(VarError::NotPresent) if std::env::var("HERALD_DEV_MODE").is_ok() => {
                tracing::warn!(
                    "HERALD_ENCRYPTION_KEY not set, generating ephemeral key (dev mode)"
                );
                rand::thread_rng().fill_bytes(&mut service_encryption_key);
            }
            Err(VarError::NotPresent) => panic!(
                "HERALD_ENCRYPTION_KEY must be set (64 hex chars). \
                 Set HERALD_DEV_MODE=1 to generate an ephemeral key for development."
            ),
        }

        let register_secret = std::env::var("HERALD_REGISTER_SECRET")
            .ok()
            .filter(|s| !s.is_empty());

        Config {
            redis_url,
            listen_addr,
            service_encryption_key,
            register_secret,
        }
    }
}
