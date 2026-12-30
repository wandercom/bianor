mod client;
mod config;
mod error;
mod handler;
mod poller;
mod streamer;

use std::path::PathBuf;

use clap::{Parser, Subcommand};
use tracing_subscriber::EnvFilter;

use crate::client::HeraldClient;
use crate::config::{Config, ConnectionMode};

#[derive(Parser)]
#[command(name = "herald", about = "Local daemon for Herald webhook relay")]
struct Cli {
    /// Path to config file
    #[arg(short, long)]
    config: Option<PathBuf>,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Run the daemon (poll or stream based on config)
    Run,

    /// Validate the config file
    Check,

    /// Show the resolved config
    Show,
}

fn validate_handlers(config: &Config) -> Result<(), &'static str> {
    if config.handlers.is_empty() {
        return Err("No handlers configured. Add handlers to your config file.");
    }
    Ok(())
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .init();

    dispatch(Cli::parse()).await;
}

async fn dispatch(cli: Cli) {
    let config_path = cli.config.unwrap_or_else(Config::default_path);

    match cli.command {
        Commands::Check => {
            match Config::load(&config_path) {
                Ok(config) => {
                    if let Err(message) = validate_handlers(&config) {
                        eprintln!("{message}");
                        std::process::exit(1);
                    }
                    println!("Config valid: {}", config_path.display());
                    println!("  Server: {}", config.server);
                    println!("  Connection: {:?}", config.connection);
                    println!("  Handlers: {}", config.handlers.len());
                    for (name, handler) in &config.handlers {
                        println!("    {name}: {} {}", handler.command, handler.args.join(" "));
                    }
                }
                Err(e) => {
                    eprintln!("Config error: {e}");
                    std::process::exit(1);
                }
            }
        }

        Commands::Show => {
            match Config::load(&config_path) {
                Ok(config) => {
                    println!("{}", serde_yaml::to_string(&serde_json::to_value(&config).unwrap_or_default()).unwrap_or_default());
                }
                Err(e) => {
                    eprintln!("Config error: {e}");
                    std::process::exit(1);
                }
            }
        }

        Commands::Run => {
            let config = match Config::load(&config_path) {
                Ok(c) => c,
                Err(e) => {
                    eprintln!("Failed to load config from {}: {e}", config_path.display());
                    eprintln!("Create a config file at {} or use --config <path>", Config::default_path().display());
                    std::process::exit(1);
                }
            };

            if let Err(message) = validate_handlers(&config) {
                eprintln!("{message}");
                std::process::exit(1);
            }

            tracing::info!(
                server = %config.server,
                connection = ?config.connection,
                handlers = config.handlers.len(),
                "starting herald-cli"
            );

            match config.connection {
                ConnectionMode::Poll => {
                    let client = HeraldClient::new(&config.server, &config.api_key);
                    if let Err(e) = poller::run(&config, &client).await {
                        tracing::error!(error = %e, "poller error");
                        std::process::exit(1);
                    }
                }
                ConnectionMode::Websocket => {
                    if let Err(e) = streamer::run(&config).await {
                        tracing::error!(error = %e, "streamer error");
                        std::process::exit(1);
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(handlers: &str) -> Config {
        let yaml = format!("server: http://localhost.invalid\napi_key: fixture\n{handlers}");
        serde_yaml::from_str(&yaml).unwrap()
    }

    #[test]
    fn rejects_empty_handlers() {
        assert!(validate_handlers(&fixture("handlers: {}\n")).is_err());
    }

    #[test]
    fn rejects_omitted_handlers() {
        assert!(validate_handlers(&fixture("")).is_err());
    }

    #[test]
    fn accepts_one_handler() {
        let config = fixture("handlers:\n  example:\n    command: echo\n");
        assert_eq!(validate_handlers(&config), Ok(()));
    }
}

#[cfg(test)]
mod command_tests {
    use super::*;
    use std::process::{Command, Output};

    #[tokio::test]
    async fn check_command() {
        // Run the command in a child so process::exit cannot terminate the test suite.
        if let Some(path) = std::env::var_os("HERALD_TEST_CHECK_PATH") {
            let cli = Cli::parse_from(["herald-cli", "--config", path.to_str().unwrap(), "check"]);
            dispatch(cli).await;
            return;
        }

        let dir = std::env::temp_dir().join(format!("herald-check-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let path = dir.join("config.yaml");
        let check = |handlers: &str| -> Output {
            let yaml = format!("server: http://localhost.invalid\napi_key: fixture\n{handlers}");
            std::fs::write(&path, yaml).unwrap();
            Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "command_tests::check_command", "--nocapture"])
                .env("HERALD_TEST_CHECK_PATH", &path)
                .output()
                .unwrap()
        };
        let empty = check("handlers: {}\n");
        let omitted = check("");
        let valid = check("handlers:\n  example:\n    command: echo\n");
        std::fs::remove_file(path).unwrap();
        std::fs::remove_dir(dir).unwrap();

        for output in [empty, omitted] {
            assert_eq!(output.status.code(), Some(1), "{output:?}");
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(stderr.contains("No handlers configured"), "{output:?}");
            assert!(!stderr.contains("Config valid"));
            assert!(!String::from_utf8_lossy(&output.stdout).contains("Config valid"));
        }
        assert_eq!(valid.status.code(), Some(0), "{valid:?}");
        let stdout = String::from_utf8_lossy(&valid.stdout);
        assert!(stdout.contains("Config valid"), "{valid:?}");
        assert!(stdout.contains("Handlers: 1"), "{valid:?}");
    }
}
