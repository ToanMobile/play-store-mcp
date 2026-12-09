# Configuration

## MCP Client Setup

=== "Claude Desktop"

    Add to your `claude_desktop_config.json`:

    ```json
    {
      "mcpServers": {
        "play-store": {
          "command": "uvx",
          "args": ["play-store-mcp"],
          "env": {
            "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json"
          }
        }
      }
    }
    ```

=== "Kiro"

    Add to `.kiro/settings/mcp.json`:

    ```json
    {
      "mcpServers": {
        "play-store": {
          "command": "uvx",
          "args": ["play-store-mcp"],
          "env": {
            "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json"
          }
        }
      }
    }
    ```

=== "Gemini CLI / Other"

    Most MCP clients use the same configuration format:

    ```json
    {
      "mcpServers": {
        "play-store": {
          "command": "uvx",
          "args": ["play-store-mcp"],
          "env": {
            "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json"
          }
        }
      }
    }
    ```

## Docker

```bash
docker run -e GOOGLE_APPLICATION_CREDENTIALS=/creds/key.json \
  -v /path/to/service-account.json:/creds/key.json:ro \
  ghcr.io/lusky3/play-store-mcp:latest
```

For HTTP transport with Docker:

```bash
docker run -p 8000:8000 \
  -e GOOGLE_APPLICATION_CREDENTIALS=/creds/key.json \
  -e PLAY_STORE_MCP_AUTH_TOKEN="$(openssl rand -hex 32)" \
  -v /path/to/service-account.json:/creds/key.json:ro \
  ghcr.io/lusky3/play-store-mcp:latest \
  --transport streamable-http --host 0.0.0.0 --port 8000
```

Clients must then send `Authorization: Bearer <token>` on every request.

> **Warning:** `--host 0.0.0.0` exposes the MCP tool-invocation endpoint (`/mcp`), and
> every tool runs with the Google Play account configured via
> `GOOGLE_APPLICATION_CREDENTIALS`. On a non-loopback host the server therefore
> **refuses to start** unless `PLAY_STORE_MCP_AUTH_TOKEN` (or `--auth-token`) is set, in
> which case every HTTP request except `/health` and `/credentials` (which has its own
> check, see [Per-Request Credentials](#per-request-credentials)) must carry the bearer
> token. Set `PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED=1` (or `--allow-unauthenticated`) only
> when an authenticating reverse proxy fronts the server.

## Environment Variables

| Variable | Description | Required | Default |
|---|---|---|---|
| `GOOGLE_APPLICATION_CREDENTIALS` | Path to service account JSON key file | Yes (or use per-request credentials) | — |
| `GOOGLE_PLAY_STORE_CREDENTIALS` | Inline JSON credentials string | Alternative to file path | — |
| `PLAY_STORE_MCP_LOG_LEVEL` | Log level: `DEBUG`, `INFO`, `WARNING`, `ERROR` | No | `INFO` |
| `PLAY_STORE_MCP_DISABLE_DNS_REBINDING` | Disable DNS rebinding protection (for cloud/reverse-proxy deployments) | No | — |
| `PLAY_STORE_MCP_ADMIN_TOKEN` | Require `Authorization: Bearer <token>` on the `/credentials` endpoint (needed behind a reverse proxy, where the localhost check is insufficient) | No | — |
| `PLAY_STORE_MCP_AUTH_TOKEN` | Require `Authorization: Bearer <token>` on every HTTP request (`/health` and `/credentials` exempt). CLI: `--auth-token` | **Yes** for `sse`/`streamable-http` on a non-loopback host | — |
| `PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED` | Set to `1` to allow a non-loopback bind without an auth token (only behind an authenticating proxy). CLI: `--allow-unauthenticated` | No | — |
| `PLAY_STORE_MCP_ALLOW_WRITES` | Set to `1` to enable the tools that change data. CLI: `--allow-writes` | No | off (read-only) |
| `PLAY_STORE_MCP_READ_ONLY` | Keep writes disabled whatever else is set. CLI: `--read-only` | No | — |
| `PLAY_STORE_MCP_CHANGES_IN_REVIEW` | What a commit does when the app has changes in review: `cancel` cancels that review and submits everything (Google's default), `error` refuses the commit. An unknown value counts as `error` | No | `cancel` |
| `PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW` | `1` saves changes that Google will not send for review by itself, which happens after a rejection. You then send them in the Play Console; the result says so. Otherwise such changes fail | No | off |
| `PLAY_STORE_MCP_DOWNLOAD_DIR` | Directory that APK/AAB downloads are confined to (guards against path traversal / arbitrary-file overwrite). Downloads are **always** confined; a destination outside this directory is rejected. **Recommended** for network/hosted deployments (`sse`/`streamable-http`) — the server warns if it is unset and falls back to the working directory, which may be read-only on some hosts (e.g. set it to `/tmp/play-store-downloads` on Render). | No (defaults to cwd) | cwd |
| `CODE_MODE` | Set to `0` to opt out of the code-mode transform and use the classic tool list | No | on |

## HTTP Transport

For remote access or public deployments:

```bash
export PLAY_STORE_MCP_AUTH_TOKEN="$(openssl rand -hex 32)"
play-store-mcp --transport streamable-http --host 0.0.0.0 --port 8000
```

A non-loopback bind without `PLAY_STORE_MCP_AUTH_TOKEN` refuses to start (see the
warning above).

The server exposes a `/health` endpoint for monitoring.

See [Remote Credentials](remote-credentials.md) for per-request credential configuration.

## Per-Request Credentials

For multi-tenant deployments, clients can pass their own Google service account credentials on each request via HTTP headers. This is the primary mechanism for public instances where each user brings their own credentials.

| Header | Description |
|---|---|
| `X-Google-Credentials-Base64` | Base64-encoded service account JSON key (recommended) |
| `X-Google-Credentials` | Raw JSON service account key string |

Either header applies to every tool, across all the service-account clients — Publisher,
Crashlytics, Vitals/Reporting, BigQuery, Analytics, Remote Config, Cloud Storage reports, Play
Integrity, Play Games Services, App Distribution and Test Lab. A request that carries one never falls back to the
server's own ambient credentials for some subset of tools. The AdMob tools use the operator's own
sign-in, so they refuse such a request.

To encode your credentials:

```bash
base64 -w 0 < service-account.json
```

Configure your MCP client to send the header:

```json
{
  "mcpServers": {
    "play-store": {
      "url": "https://your-server.com/mcp",
      "transport": "http",
      "headers": {
        "X-Google-Credentials-Base64": "YOUR_BASE64_ENCODED_CREDENTIALS"
      }
    }
  }
}
```

Per-request credentials are isolated — each request uses only the credentials provided in its headers. **This isolation applies only to the per-request header path.** If you also configure a server-side fallback (the `GOOGLE_PLAY_STORE_CREDENTIALS` env var, or a `/credentials` POST), that fallback client is process-global and is shared by every request that does *not* send a credential header — such a request executes under the shared identity rather than failing. For multi-tenant or public deployments, do **not** configure fallback credentials, so a request missing its credential header fails closed instead of using another identity.

## Read-Only Mode

The server is read-only **by default**. All write/mutating tools (deploy, promote, rollout control, review replies, Crashlytics issue closing, listing/tester updates, catalog create/update/delete, purchase management, uploads, etc.) return an error and never contact the API; all read and validation tools work normally.

Allow writes with the CLI flag:

```bash
play-store-mcp --allow-writes
```

Or the environment variable (truthy values: `1`, `true`, `yes`, `on`):

```bash
export PLAY_STORE_MCP_ALLOW_WRITES=1
```

`--read-only` and `PLAY_STORE_MCP_READ_ONLY` always win over both. Every value of `PLAY_STORE_MCP_READ_ONLY` except empty, `0`, `false`, `no` and `off` counts as on.

### Two-step confirmation

`delete_listing`, `delete_all_listings` and `review_refund` change nothing on the first call: it returns a preview and a `confirm_token`. The second call, with the same arguments and the token, writes. A token works once, for 10 minutes, and not after the listing has changed or the server has restarted. It makes the model show the effect first, but a model could make both calls by itself, so keep approving write tools in the client.

## Code Mode (Experimental, enabled by default)

!!! warning "Experimental — enabled by default"
    Code mode wraps the tool surface in FastMCP's experimental code-mode
    transform, and is **enabled by default** (breaking change from earlier
    releases, which shipped it opt-in). Set `CODE_MODE=0` to opt out.

Code mode replaces the individual tools with three meta-tools — `search`,
`get_schema`, and `execute` — so the client discovers tools on demand and runs a
short script that calls them in a sandbox, rather than receiving the full tool
list on every request. This cuts the per-request tool-list token overhead.

!!! warning "Allow writes only if you need them"
    Under code mode a single `execute` call can invoke up to 50 tool calls —
    including mutating operations (`deploy_app`, `refund_order`, `delete_*`,
    `batch_*`) — behind one approval, rather than the client approving each call.
    Read-only enforcement still applies inside the sandbox, so leave writes
    disabled (the default) if the deployment does not need them.

The `execute` meta-tool runs in the Monty sandbox, which is a base
dependency — no extra install needed; a plain `pip install play-store-mcp`
or `uvx play-store-mcp` includes it.

**To opt out** and get the classic full tool surface instead, set the
environment variable to an opt-out value (`0`, `false`, `no`, or `off`,
case-insensitive):

```bash
export CODE_MODE=0
```

`CODE_MODE` is an environment variable only — there is no CLI flag — because the
transform is fixed when the server is constructed (before command-line arguments
are parsed).

## Logging

Logs are written to stderr (stdout is reserved for MCP JSON-RPC communication). The server uses `structlog` for structured logging.

To enable debug logging:

```bash
export PLAY_STORE_MCP_LOG_LEVEL=DEBUG
```

Or set it in your MCP client config:

```json
{
  "mcpServers": {
    "play-store": {
      "command": "uvx",
      "args": ["play-store-mcp"],
      "env": {
        "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json",
        "PLAY_STORE_MCP_LOG_LEVEL": "DEBUG"
      }
    }
  }
}
```

## Retry Behavior

The client automatically retries failed API calls with exponential backoff:

- Retries on HTTP 429 (rate limit), 500, and 503 errors
- Maximum 3 retries per request
- Backoff starts at 1 second, doubles each retry (max 32 seconds)
- Random jitter is added to prevent thundering herd

## Docker Environment Variables

When running in Docker, the following additional environment variables control the MCP transport:

| Variable | Description | Default |
|---|---|---|
| `MCP_TRANSPORT` | Transport mode: `stdio`, `sse`, or `streamable-http` | `stdio` |
| `MCP_HOST` | Host address to bind to | `127.0.0.1` (the Docker image sets `0.0.0.0`, so an HTTP transport there also needs `PLAY_STORE_MCP_AUTH_TOKEN`) |
| `MCP_PORT` | Port to listen on | `8000` |

Note: `MCP_HOST` and `MCP_PORT` only apply when using a network transport (`streamable-http` or `sse`). The Dockerfile defaults to `stdio`.
