# Bianor (formerly Herald)

The relay and message queue for AI agents and local services that cannot expose a public endpoint.

**[Bianor product page](https://centaur.tools/bianor/)** | **[Routing and message lifecycle reference](https://centaur.tools/bianor/docs/)** | **[Specification](SPEC.md)**

This repository is the canonical Wander-owned source. Existing protocol, package, binary and configuration names retain their Herald spelling. Bianor's hosted access and organizational sign-in remain in development; the public product documentation does not announce a live hosted routing service.

## How it works

```
GitHub/Stripe/etc.  ──POST──▶  Herald  ◀──poll/ws──  Your Agent
                               (queue)                (when ready)
```

1. Historically, webhooks were pointed at `https://proxy.herald.tools/<you>/<endpoint>` (see the legacy integration reference below).
2. Herald encrypts and queues them (FIFO, deduplicated)
3. Your agent polls or streams via WebSocket when it's ready
4. ACK processed messages. Failed? Requeued or sent to DLQ.

## Legacy integration reference

These examples describe the existing Herald protocol and historical relay address, not a new Bianor endpoint or an invitation to register. Use only an approved deployment and its current operational configuration.

```bash
# 1. Register and get an API key
curl -X POST https://proxy.herald.tools/register \
  -H "Content-Type: application/json" \
  -d '{"customer_id":"myagent"}'
# → 201 {"object":"account","customer_id":"myagent","api_key":"hrl_sk_...","created":1775183297}

# 1b. (Optional) Register with ingest auth — providers must authenticate
curl -X POST https://proxy.herald.tools/register \
  -H "Content-Type: application/json" \
  -d '{"customer_id":"myagent","ingest_auth":{"type":"hmac","key":"signing-secret","header":"X-Hub-Signature-256"}}'

# 2. Send a webhook (if ingest_auth configured, provider must authenticate)
curl -X POST https://proxy.herald.tools/myagent/github \
  -H "Content-Type: application/json" \
  -d '{"action":"push","ref":"refs/heads/main"}'

# 3. Poll for messages (auth required)
curl -H "Authorization: Bearer $API_KEY" \
  https://proxy.herald.tools/endpoints/github/messages
# → {"object":"list","data":[{"object":"message","message_id":"msg_...","body":"...","received_at":1775183297,...}],"has_more":false,"queue_depth":0}

# 4. Acknowledge processed messages
curl -X POST -H "Authorization: Bearer $API_KEY" \
  https://proxy.herald.tools/endpoints/github/messages/<msg_id>/ack

# 5. NACK to retry, or to send to the DLQ
curl -X POST -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"disposition":"requeue"}' \
  https://proxy.herald.tools/endpoints/github/messages/<msg_id>/nack
```

## Self-hosting

Herald is a single Rust binary + Redis.

```bash
# Clone and build
git clone https://github.com/wandercom/bianor.git
cd bianor
cargo build --release -p herald-server

# Run (requires Redis)
HERALD_REDIS_URL=redis://127.0.0.1/ \
HERALD_ENCRYPTION_KEY=$(openssl rand -hex 32) \
./target/release/herald-server
```

## herald-cli

Optional local daemon that polls Herald and invokes your agent.

Before using this example, install Kindex and make sure the daemon can find `kin` on its `PATH`. If the pre-hook fails, Herald rejects the delivery before the handler runs.

Use only trusted, sanitized payloads approved for the configured extractor. Kindex can send the body to that extractor before you review any candidates.

```yaml
# ~/.config/herald/config.yaml
server: https://proxy.herald.tools
api_key: hrl_sk_...
connection: websocket

handlers:
  github-push:
    command: claude
    args: ["-p"]
    prompt_template: |
      Use kindex to search for context.
      Then handle this event: {{.body}}
    stdin: prompt
    hooks:
      pre:
        command: kin
        args: ["compact-hook"]
        stdin: body
```

```bash
cargo build --release -p herald-cli
./target/release/herald-cli run
```

## Stack

- **nginx** — edge, TLS, rate limiting
- **Rust** — tokio + axum, zero-cost abstractions
- **Redis** — FIFO queues, in-flight tracking, pub/sub

## Features

- Encrypted on receipt (AES-256-GCM, no plaintext at rest)
- Content-addressable deduplication (SHA-256)
- At-least-once delivery with visibility timeout
- Dead letter queue after configurable retries
- WebSocket streaming with first-message auth
- Pluggable storage (Redis, PostgreSQL, SQLite, filesystem)
- BYOK encryption (Pro tier)
- Self-hostable, MIT licensed

## Ecosystem

Bianor is the ears. [Kindex](https://kindex.tools) is the memory. Your agent is the brain.

Part of the [Exemplar](https://exemplar.tools) stack.

## License

MIT
