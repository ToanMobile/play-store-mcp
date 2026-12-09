# Play Store MCP Server

[![CI](https://github.com/lusky3/play-store-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/lusky3/play-store-mcp/actions/workflows/ci.yml)
[![codecov](https://codecov.io/github/lusky3/play-store-mcp/graph/badge.svg?token=iDdVHHp5Jw)](https://codecov.io/github/lusky3/play-store-mcp)
[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=lusky3_play-store-mcp&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=lusky3_play-store-mcp)
[![Reliability Rating](https://sonarcloud.io/api/project_badges/measure?project=lusky3_play-store-mcp&metric=reliability_rating)](https://sonarcloud.io/summary/new_code?id=lusky3_play-store-mcp)
[![Maintainability Rating](https://sonarcloud.io/api/project_badges/measure?project=lusky3_play-store-mcp&metric=sqale_rating)](https://sonarcloud.io/summary/new_code?id=lusky3_play-store-mcp)
[![Vulnerabilities](https://sonarcloud.io/api/project_badges/measure?project=lusky3_play-store-mcp&metric=vulnerabilities)](https://sonarcloud.io/summary/new_code?id=lusky3_play-store-mcp)

[![PyPI version](https://badge.fury.io/py/play-store-mcp.svg)](https://badge.fury.io/py/play-store-mcp)
[![Docker](https://img.shields.io/badge/ghcr.io-play--store--mcp-blue?logo=docker)](https://github.com/lusky3/play-store-mcp/pkgs/container/play-store-mcp)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Lines of Code](https://sonarcloud.io/api/project_badges/measure?project=lusky3_play-store-mcp&metric=ncloc)](https://sonarcloud.io/summary/new_code?id=lusky3_play-store-mcp)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![play-store-mcp MCP server](https://glama.ai/mcp/servers/lusky3/play-store-mcp/badges/score.svg)](https://glama.ai/mcp/servers/lusky3/play-store-mcp)

An MCP (Model Context Protocol) server that connects to the Google Play Developer API. Deploy apps, manage releases, respond to reviews, and monitor app health — all through your AI assistant.

📖 **[Full Documentation](https://lusky3.github.io/play-store-mcp)**

## ✨ Features

- 🚀 **App Deployment** — Deploy APK/AAB files to any track (internal, alpha, beta, production)
- ⚡ **Batch Operations** — Deploy to multiple tracks simultaneously
- 🌐 **Multi-Language Support** — Deploy with release notes in multiple languages
- ✅ **Input Validation** — Validate package names, tracks, and text before API calls
- 🔄 **Automatic Retries** — Built-in retry logic with exponential backoff for transient failures
- 📝 **Store Listings** — Update app titles, descriptions, and videos for any language
- 📈 **Release Management** — Promote releases between tracks, manage staged rollouts
- 👥 **Tester Management** — Add and manage testers for testing tracks
- ⭐ **Review Management** — Fetch and reply to user reviews
- 🔥 **Crashlytics Issue Management** — Close Firebase crash and ANR issues after they are fixed
- 🛡️ **Play Integrity** — Decode integrity verdicts on the server
- 🎮 **Play Games Services** — Manage achievements and leaderboards
- 📲 **Firebase App Distribution** — Upload builds and manage testers and groups
- 🧪 **Firebase Test Lab** — Run Robo and instrumentation tests on real and virtual devices
- 💳 **Subscription Management** — List subscriptions and check purchase status
- 🛒 **In-App Products** — List and manage in-app products
- 📦 **Expansion Files** — Manage APK expansion files for large apps
- 🧾 **Orders** — Retrieve detailed transaction information
- 🐳 **Docker Support** — Run as a container with health checks
- 🔑 **Per-Request Credentials** — Bring-your-own-credentials for multi-tenant deployments
- 🔒 **Secure** — Google Cloud service account authentication

## 🚀 Quick Start

### Prerequisites

1. **Google Cloud Project** with the Google Play Developer API enabled
2. **Service Account** with access to your Play Console
3. **Python 3.11+**, `uvx`, or **Docker** installed

### Installation

#### macOS single-file binary (no Python needed)

Build once on a Mac (needs [uv](https://docs.astral.sh/uv/)); the result runs
on Macs of the same architecture without Python or uv:

```bash
packaging/macos/build.sh            # -> dist/play-store-mcp-macos-arm64 (or -x86_64)
packaging/macos/install.sh dist/play-store-mcp-macos-arm64   # -> ~/.local/bin/play-store-mcp
```

The build pins dependencies to `uv.lock`, builds in a temporary directory and
moves the binary to `dist/` only after a smoke test passes over stdio: tool
list, a tool call reaching the server, a write tool blocked by read-only mode,
and code-mode. The smoke test runs without credentials, with an empty
temporary `HOME`, and every step has a timeout. A `<binary>.sha256` file is
written next to the binary.

`install.sh` copies the binary to a private staging directory and checks
that copy's SHA-256 (`--sha256 HEX`, or else the `.sha256` file next to the
binary; `--skip-checksum` only allows installing when there is no checksum at all — a sidecar that is present is still enforced), then installs exactly that
copy atomically with mode 0755 and prints the `.mcp.json` entry to use, with
read-only mode on. Only a `--sha256` taken from a channel you trust proves
the binary is genuine; a `.sha256` file downloaded alongside it only proves
the download is intact.
The binary is about 56 MB, **ad-hoc signed and not notarized**: `install.sh`
removes the quarantine flag a browser download adds, otherwise Gatekeeper
blocks it (or right-click → Open once). Startup is about 2 s (it unpacks
itself on each launch), roughly 1 s more than a venv install.

#### Claude Desktop bundle (macOS)

```bash
packaging/macos/build.sh
.venv/bin/python packaging/mcpb/build.py dist/play-store-mcp-macos-arm64
# -> dist/play-store-mcp-<version>-macos-arm64.mcpb
```

Open the `.mcpb` file with Claude Desktop. It asks for the service account key file and,
optionally, a default app and the reports bucket. "Allow changes" and "Read public
store pages" are off until you turn them on. The bundle contains the binary above, so it
runs only on Macs of the same architecture and is not notarized either: macOS may refuse
to start it on a Mac that did not build it.

#### Using uvx (Recommended)

```bash
# Run directly without installation
uvx play-store-mcp
```

#### Using pip

```bash
pip install play-store-mcp
play-store-mcp
```

#### Using Docker

```bash
docker run -e GOOGLE_APPLICATION_CREDENTIALS=/creds/key.json \
  -v /path/to/service-account.json:/creds/key.json:ro \
  ghcr.io/lusky3/play-store-mcp:latest
```

#### From source

```bash
git clone https://github.com/lusky3/play-store-mcp.git
cd play-store-mcp
pip install -e .
play-store-mcp
```

### Configuration

Set the path to your service account key:

```bash
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
```

To use the Crashlytics tools, enable the Firebase Crashlytics API and grant
the service account **Firebase Crashlytics Admin**
(`roles/firebasecrashlytics.admin`). `close_crashlytics_issue` accepts the
Firebase project ID, app ID, and issue ID, and closes both fatal-crash and
Android-ANR issues. Get that issue ID from `list_crashlytics_issues` (or verify
one with `get_crashlytics_issue`): Crashlytics and Android Vitals identify the
same crash differently, so an ID from `list_error_issues` is rejected with an
unhelpful `500 INTERNAL`.

Google Play Android Vitals issues remain read-only: the public Play Developer
Reporting API only exposes issue search and has no endpoint for changing an
issue state. Closing a Firebase Crashlytics issue does not close the
corresponding-looking issue in Play Console.

### Running with HTTP Transport

For remote access or public deployments, run the server with streamable-http transport:

```bash
export PLAY_STORE_MCP_AUTH_TOKEN="$(openssl rand -hex 32)"
play-store-mcp --transport streamable-http --host 0.0.0.0 --port 8000
```

> **Security:** every tool (including `deploy_app`, `refund_order`, `delete_user`) runs
> with the server's service account, so a network-exposed server must authenticate its
> callers. With `PLAY_STORE_MCP_AUTH_TOKEN` set, every HTTP request (except `/health` and
> `/credentials`, which has its own check) must send `Authorization: Bearer <token>`.
> Binding a non-loopback host without a token refuses to start unless you set
> `PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED=1` (only for use behind an authenticating
> reverse proxy). The default `127.0.0.1` bind needs neither.

The server exposes a `/health` endpoint for monitoring.

#### Per-Request Credentials (Recommended for Public Instances)

For public deployments where users bring their own credentials, configure your MCP client to pass credentials in headers.
Such an instance needs either `PLAY_STORE_MCP_AUTH_TOKEN` or the explicit
`PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED=1` opt-out to start on a non-loopback host, and must
then **not** set `GOOGLE_APPLICATION_CREDENTIALS` / `GOOGLE_PLAY_STORE_CREDENTIALS`
(otherwise unauthenticated callers would fall back to the server's account):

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

To get your base64-encoded credentials:

```bash
base64 -w 0 < service-account.json
```

Per-request credentials are isolated — each request uses only the credentials provided in its headers. No credentials are stored server-side or shared between requests.

#### Server-Side Credentials (For Private/Trusted Deployments)

For private deployments, set credentials via environment variable at server startup:

```bash
export GOOGLE_PLAY_STORE_CREDENTIALS='{"type":"service_account",...}'
# or
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
export PLAY_STORE_MCP_AUTH_TOKEN="$(openssl rand -hex 32)"  # required off-loopback

play-store-mcp --transport streamable-http --host 0.0.0.0 --port 8000
```

### Read-Only by Default

The server only reads until you allow writes. Every write tool (deploy, promote,
halt, rollout, replies, listings, catalog, refunds, ...) otherwise returns an error
without calling the API.

```bash
play-store-mcp --allow-writes
# or
export PLAY_STORE_MCP_ALLOW_WRITES=1
```

`--read-only` and `PLAY_STORE_MCP_READ_ONLY=1` always win, so a shared
configuration can forbid writes whatever else is set. For
`PLAY_STORE_MCP_READ_ONLY`, every value except empty, `0`, `false`, `no` and `off`
counts as on.

`delete_listing`, `delete_all_listings` and `review_refund` also need two calls: the
first returns a preview and a `confirm_token` and changes nothing, the second writes.
A token works once, for 10 minutes, for the same arguments and an unchanged listing.
This makes the model show you the effect first. It is not a security boundary, since a
model could make both calls by itself: keep approving write tools in your client.

### Code Mode (Experimental, enabled by default)

By default the tools are served as three meta-tools (`search`/`get_schema`/
`execute`) instead of the full tool list, cutting per-request tool-list token
overhead. The sandbox `execute` runs in is a base dependency, so this works
out of the box — no extra install needed.

To opt out and use the classic tool list instead (`CODE_MODE` is env-only —
there is no CLI flag):

```bash
export CODE_MODE=0
```

Under code mode one `execute` call can invoke up to 50 tool calls (including mutations) behind a single approval. Read-only enforcement still applies inside the sandbox, so do not combine it with `--allow-writes` unless you need writes.

### Checking Your Setup

```bash
play-store-mcp doctor --package com.example.app
```

Checks the service account, the Reporting and Publisher APIs and, if
`PLAY_STORE_GCS_BUCKET` or `--bucket` is set, the bulk reports bucket, and AdMob
after `admob-login`. It only reads, prints what to fix, and exits with 1 if a check failed (`--json` for
scripts).

### Prompts and Resources

Clients that support MCP prompts get `release_health_check`, `review_triage`,
`store_listing_audit`, `publish_screenshots` and `declare_data_safety`. The
resources `gplay://config` (which features are set up, without any values) and
`gplay://specs/store-images`, `gplay://specs/vitals-metric-sets`,
`gplay://specs/report-kinds` are static and need no credentials.

## 🔧 MCP Client Configuration

### Claude Desktop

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

### Kiro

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

### Gemini CLI / Other MCP Clients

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

## 🛠️ Available Tools

### Publishing Tools

| Tool | Description |
| --- | --- |
| `deploy_app` | Deploy an APK/AAB to a track with optional staged rollout and single-language release notes |
| `deploy_app_multilang` | Deploy an APK/AAB with multi-language release notes |
| `promote_release` | Promote a release from one track to another |
| `get_releases` | Get release status for all tracks |
| `halt_release` | Halt a staged rollout |
| `update_rollout` | Update rollout percentage for a staged release |
| `update_release_notes` | Change the "What's new" text of a release already on a track; other languages and releases stay |
| `create_track` | Create a closed testing track (phone, Wear or Automotive) |
| `add_externally_hosted_apk` | Register a self-hosted APK (managed Google Play organizations only) |
| `get_app_details` | Get app metadata (title, description, etc.) |
| `update_app_details` | Change the contact email, phone, website or default language |
| `list_track_releases` | A track's releases with lifecycle state (DRAFT … PUBLISHED), no edit needed |
| `get_country_availability` | Countries/regions a track is available in |

`deploy_app`, `deploy_app_multilang`, `promote_release` and `update_rollout` take
`validate_only=true`: Google checks the release, then it is discarded and nothing is published.
The first three also take a release name, the in-app update priority, `draft` and `countries`
(see [publishing](docs/tools/publishing.md#release-options)).

### Store Listings Tools

| Tool | Description |
| --- | --- |
| `get_listing` | Get store listing for a specific language |
| `update_listing` | Update store listing (title, descriptions, video); fields not given are kept |
| `delete_listing` | Delete one language's listing (two-step confirmation) |
| `delete_all_listings` | Delete the listings of all languages (two-step confirmation) |
| `list_all_listings` | List all store listings for all languages |

### Review Tools

| Tool | Description |
| --- | --- |
| `get_reviews` | Recent reviews with thumbs, device metadata, original text; filters: `min_stars`, `max_stars`, `version_code`, `unreplied_only`. Returns `reviews`, `count`, `truncated` |
| `reply_to_review` | Reply to a user review |

> **API limits:** `reviews.list` only returns reviews created or edited in the
> **last 7 days**, only reviews **with text** (star-only ratings never appear),
> and allows **200 GET requests per hour**. Older reviews and rating history
> are only in the GCS bulk reports. Install counts and Store listing views
> are **not available in any Play API**.

### Subscription Tools

| Tool | Description |
| --- | --- |
| `list_subscriptions` | List subscription products (regional prices summarized; `include_regional_prices=True` for all) |
| `convert_region_prices` | Convert one price into Play's local price for every region (calculation only) |
| `get_subscription_status` | Check subscription purchase status |
| `acknowledge_subscription_purchase` | Acknowledge a subscription purchase, optionally with your account and profile IDs |
| `list_voided_purchases` | Voided purchases and subscription orders of the last 30 days |

### In-App Products Tools

| Tool | Description |
| --- | --- |
| `list_in_app_products` | List all in-app products for an app |
| `get_in_app_product` | Get details of a specific in-app product |
| `batch_update_in_app_products` | Update or create up to 100 managed products at once |

### Testers Management Tools

| Tool | Description |
| --- | --- |
| `get_testers` | Get testers for a specific testing track |
| `update_testers` | Update testers for a testing track |

### Orders Tools

| Tool | Description |
| --- | --- |
| `get_order` | Get detailed order/transaction information |
| `review_refund` | Answer a pending refund review with APPROVE, DECLINE or NEUTRAL (two-step confirmation) |

### Expansion Files Tools

| Tool | Description |
| --- | --- |
| `get_expansion_file` | Get APK expansion file information |
| `set_expansion_file_reference` | Make an APK reuse another APK's expansion file |

### Validation Tools

| Tool | Description |
| --- | --- |
| `validate_package_name` | Validate package name format |
| `validate_track` | Validate track name |
| `validate_listing_text` | Validate store listing text lengths |

### Store Listing Optimization Tools (read-only)

| Tool | Description |
| --- | --- |
| `check_aso_metadata` | Check title (30), short (80) and full description (4000) against Google's published limits and style rules; no API call |
| `list_locale_coverage` | Locales with a listing, incomplete ones, and those missing from `target_locales` |
| `list_store_image_specs` | Size, format and count requirements per image type, with the Google help page they come from |

### Public Play Store Pages (opt-in, read-only)

Off by default; set `PLAY_STORE_MCP_PUBLIC_STORE=1` to turn them on. They need no credentials.

| Tool | Description |
| ---- | ----------- |
| `get_public_listing` | Any app's public page: texts, developer, rating and star histogram, install bracket, price, version, dates, similar apps. `include_reviews=true` adds the ~20 reviews shown on the page, without author names |
| `list_public_developer_apps` | Apps on the first page of a developer's public page |
| `browse_public_category` | App groups Google shows on a category page (recommendations, not charts) |

Read this before turning them on:

- There is no API for this data. The server reads the web pages, so the tools can break whenever
  Google changes them. They then return an error, not an empty result.
- [Google's terms](https://policies.google.com/terms) forbid automated access that goes against
  robots.txt. The server checks `play.google.com/robots.txt` before its first request and every 24
  hours, requests only pages it allows, identifies itself as `play-store-mcp`, and sends one request a
  second at most. Whether your use is allowed is still yours to judge.
- **Not available:** store search and keyword ranks, autocomplete suggestions, top charts and the full
  review list of an app. They are served from `/store/search` and `/_/`, which robots.txt disallows.
  For the review history and search terms of your own app, use `get_review_history` and
  `get_stats_report`.
- Ratings are those of the chosen country's store. `approximate_installs` is an undocumented number in
  the page data; for your own app, use the installs report.

### Any GET Method

| Tool | Description |
| --- | --- |
| `play_api_get` | Call any documented GET method by dotted name, e.g. `edits.tracks.list` or, with `api="reporting"`, `vitals.crashrate.get`. Writes and downloads are refused |

### Batch Operations Tools

| Tool | Description |
| --- | --- |
| `batch_deploy` | Deploy to multiple tracks simultaneously |

### Android Vitals Tools (Play Developer Reporting API)

| Tool | Description |
| --- | --- |
| `get_vitals_summary` | Crash + ANR per version code with bad-behavior flags |
| `get_crash_rate` / `get_anr_rate` | Daily crash / ANR rate incl. 7d/28d user-weighted |
| `get_wakelock_rate` / `get_wakeup_rate` | Stuck background wakelock / excessive wakeup rate |
| `get_slow_start_rate` | Slow start rate by `startType` (HOT/WARM/COLD) |
| `get_slow_rendering_rate` | Slow rendering (20/30 FPS) — games only |
| `get_lmk_rate` | User-perceived low-memory-kill rate |
| `get_error_counts` | Absolute error report counts by `reportType` (CRASH/ANR/NON_FATAL) |
| `get_memory_usage` | Anon RSS+swap or bitmap memory percentiles (P50–P99) |
| `query_vitals` | Any metric set with chosen metrics, dimensions (countryCode, deviceModel, apiLevel, deviceRamBucket, …), filters, DAILY/HOURLY |
| `list_vitals_anomalies` | Anomalies Play detected in vitals metrics |
| `list_error_issues` / `get_error_reports` | Error issues and raw reports with stack traces |
| `list_reporting_apps` / `get_release_filter_options` | Apps visible to the service account; releases/version codes to filter by |

Notes: data lags about 1–2 days (the window ends at each metric set's
freshness); HOURLY exists only for crash, ANR and error counts and has no
user-weighted metrics; every extra dimension multiplies rows, so results stop
at `max_rows` (default 1000) with `truncated: true`. The service account needs
the **View app quality data** permission.

### Bulk Report Tools (Cloud Storage, read-only)

Installs, rating history, store-listing visitors/acquisitions, search terms,
earnings and sales are in **no Play REST API**. Play Console writes them as
monthly files to the developer's private bucket (`gs://pubsite_prod_rev_…`);
these tools list and read that bucket with the `devstorage.read_only` scope.

| Tool | Description |
| --- | --- |
| `check_reports_access` | Is the bucket set and readable? Per-directory diagnosis; run first |
| `list_report_objects` | Files for one report kind and month (size, updated, dimension, product id) |
| `get_report_freshness` | Which reports exist for an app and month, last update, expected lag; missing = absent, not zero |
| `get_stats_report` | installs, ratings, crashes, store_performance (traffic_source has Search term / UTM columns), subscriptions, retained_installers, buyers_7d: columns as in the file; per numeric column sum/mean/min/max and first/last day totals; optional `group_by` (sum, mean, rows per group); rows of other packages left out |
| `get_review_history` | Any past month of reviews from the reviews export (the Reviews API only returns the last 7 days, text reviews only, 200 GET/hour) |
| `get_financial_report` | Earnings (Amount (Merchant Currency) per currency and Transaction Type) or estimated sales (Charged Amount per Currency of Sale); per currency only, no buyer data |

Setup: copy the bucket from Play Console > Download reports > **Copy Cloud
Storage URI** into `PLAY_STORE_GCS_BUCKET` (or pass `bucket=`; required when a
request brings its own credentials), and give the
service account **View app information** set to *Global* (plus **View
financial data** set to *Global* for earnings and sales); app-level grants do
not reach the bucket. Stats are posted within 3–7 days, earnings typically by
the 5th of the following month. Object names, dimensions and column names
follow Google's [help page](https://support.google.com/googleplay/android-developer/answer/6135870);
objects are found by listing, so names the page does not document are never
guessed. Downloads are capped at 100 MB per file and 256 MB per call
(downloaded plus decompressed); earnings/sales are never totalled from a
partial set of files.

### Firebase Remote Config

| Tool | Description |
| --- | --- |
| `get_remote_config` | Read parameters, conditions and version, also of an older version |
| `list_remote_config_versions` | Who published, when and why |
| `update_remote_config` | Change values and publish them; needs a `confirm_token` |
| `rollback_remote_config` | Publish an older version again; needs a `confirm_token` |

Enable the **Firebase Remote Config API** and grant the service account
**Firebase Remote Config Admin** (`roles/cloudconfig.admin`), or
**Viewer** for reading only. A change keeps everything that is not named, and is
refused if somebody published in between.

### Subscription plan transitions and offer targeting

| Tool | Description |
| --- | --- |
| `schedule_subscription_plan_transition` | Move a subscriber to the base plan's transition target at a renewal on or after a time. `tentative` can be cancelled; `definite` cannot and needs a `confirm_token` |
| `cancel_subscription_plan_transition` | Cancel a tentative transition that has not happened |
| `activate_subscription_offer_targeting` / `deactivate_subscription_offer_targeting` | Make one subscriber eligible for a discounted offer, or stop it |

Google added these methods in December 2026; the discovery document bundled with
google-api-python-client does not have them yet, so the server builds the four requests
itself. The plan a subscriber moves to is the transition target of their base plan,
set in Play Console.

### Play Integrity

| Tool | Description |
| --- | --- |
| `decode_integrity_token` | Decode a token the app received and return the verdicts (changes nothing) |
| `decode_pc_integrity_token` | The same for Google Play Games for PC |
| `write_device_recall` | Store the three recall bits for the device a token came from; needs a `confirm_token`. Google offers it only to partners in its early access program |

The service account must belong to the Cloud project linked to the app in Play Console
(Test and release > App integrity), with the **Play Integrity API** enabled there. A
service account of another project gets 403. Tokens are never returned or logged.

### Play Games Services (achievements and leaderboards)

| Tool | Description |
| --- | --- |
| `list_game_achievements` / `get_game_achievement` | Draft and published achievements |
| `create_game_achievement` / `update_game_achievement` | Create or change a draft; names and descriptions per language |
| `delete_game_achievement` | Delete one that was never published; needs a `confirm_token` |
| `list_game_leaderboards` / `get_game_leaderboard` | Draft and published leaderboards |
| `create_game_leaderboard` / `update_game_leaderboard` | Score order, format (numeric, time, currency) and limits |
| `delete_game_leaderboard` | Delete one that was never published; needs a `confirm_token` |

`application_id` is the Play Games Services project ID (Play Console > Play Games
Services > Setup and management > Configuration), not the package name. Changes are
drafts until the game's Play Games Services changes are published in Play Console. The
service account uses the Play Developer scope and needs Play Console permission to
manage the game's Play Games Services configuration. Resetting player progress and
hiding players (the Management API) need a user's own sign-in and are not included.

### Firebase App Distribution

| Tool | Description |
| --- | --- |
| `appdist_list_releases` | Releases with versions, notes, tester counts and links |
| `appdist_upload_release` | Upload an APK or AAB, then optionally set notes and invite testers or groups |
| `appdist_get_upload_status` | Check an upload that was still processing |
| `appdist_distribute_release` / `appdist_update_release_notes` | Invite testers or groups; change the notes |
| `appdist_delete_releases` | Delete releases; needs a `confirm_token` |
| `appdist_list_feedback` | What testers reported for a release |
| `appdist_list_testers` / `appdist_add_testers` / `appdist_remove_testers` | Testers of the project; removing needs a `confirm_token` |
| `appdist_list_groups` / `appdist_create_group` / `appdist_delete_group` | Tester groups; deleting needs a `confirm_token` |
| `appdist_add_group_members` / `appdist_remove_group_members` | Who is in a group |

Apps are named by their Firebase app ID (`1:<project number>:android:<hash>`); testers
and groups by the project number. Enable the **Firebase App Distribution API** and grant
**Firebase App Distribution Admin** (`roles/firebaseappdistro.admin`). Over HTTP, an upload
reads only files inside `PLAY_STORE_MCP_UPLOAD_DIR`, as the Play uploads do.

### Firebase Test Lab

| Tool | Description |
| --- | --- |
| `testlab_list_devices` | Android models and versions Test Lab offers, filtered by form factor or physical/virtual |
| `testlab_run_test` | Run a Robo or instrumentation test on 1-50 devices; needs a `confirm_token` because device time is billed |
| `testlab_get_test` | State and outcome per device, with the results link |
| `testlab_cancel_test` | Cancel the devices that have not finished |

The app and test APK are either in Cloud Storage (`app_gcs_path`, `test_apk_gcs_path`) or on
this machine (`app_file_path`, `test_apk_file_path`). A local file is uploaded only after the
confirmation, to `<results folder>inputs/<sha256>/<name>`: an identical file already there is
reused and nothing is overwritten. Over HTTP, local files are read only from
`PLAY_STORE_MCP_UPLOAD_DIR`. Results go to a `gs://bucket/folder/`. Enable the **Cloud Testing API** and **Cloud Tool
Results API**, and grant **Firebase Test Lab Admin** plus access to that bucket.

### Deleting BigQuery rows

`bigquery_delete_rows` removes rows that match a condition, for example events with
leaked data. It needs **BigQuery Data Editor** on the dataset. The first call shows
the statements and how many rows match; only a second call with its `confirm_token`
deletes. BigQuery can restore the rows for up to 7 days, and Google keeps them 7 more.
All other BigQuery tools only read.

### AdMob

| Tool | Description |
| --- | --- |
| `admob_list_accounts` | The signed-in user's AdMob accounts, with currency and time zone |
| `admob_list_resources` | Apps, ad units, ad sources, mediation groups, adapters of an ad source, mappings of an ad unit |
| `admob_report` | Estimated earnings, impressions, eCPM, match and show rate: `network`, `mediation` or `campaign` report, by day, app, ad unit, country and more |
| `admob_create_app` | Add an app; linking it to its store page needs a `confirm_token` |
| `admob_create_ad_unit` | Create an ad unit, with a reward for rewarded ads |
| `admob_create_ad_unit_mappings` | Connect ad units to the units of other ad networks, up to 100 at once |
| `admob_create_mediation_group` | Create a mediation group with its ad sources |
| `admob_update_mediation_group` | Change eCPM, state, ad sources or ad units of a group; removing a line needs a `confirm_token` |
| `admob_create_mediation_experiment` | Start an A/B test of a mediation group |
| `admob_stop_mediation_experiment` | End the A/B test and keep one variant; needs a `confirm_token` |

The AdMob API works with a Google user's consent, not with the Play service
account, so it needs a sign-in of its own, once:

1. In [Google Cloud Console](https://console.cloud.google.com/), enable the **AdMob API**.
2. Configure the OAuth consent screen. With the publishing status *Testing*, add
   yourself as a test user; Google then ends each sign-in after 7 days. Publish
   the app to avoid that.
3. Under **Clients**, create an OAuth client of type **Desktop app** and download its JSON file.
4. Run `play-store-mcp admob-login /path/to/client.json` and sign in with the
   Google account that can open your AdMob account. Then check it with `play-store-mcp doctor`.

The sign-in allows reading only. For the tools that create or change something,
sign in with `admob-login --allow-writes` and allow writes on the server
(`PLAY_STORE_MCP_ALLOW_WRITES=1`). Google opens these methods only to some
accounts: if they answer with 403, ask your AdMob account manager for access. The
API cannot delete apps, ad units or mediation groups. The sign-in is stored in
`~/.config/play-store-mcp/admob-token.json`, readable by your user only. To undo
it, delete that file and remove the app in your Google Account's third-party
connections. Requests that bring their own credentials cannot use these tools.

## 📋 Google Cloud Setup

### 1. Create a Service Account

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select an existing one
3. Enable the **Google Play Developer API**
4. Go to **IAM & Admin** > **Service Accounts**
5. Create a new service account
6. Download the JSON key file

### 2. Grant Play Console Access

1. Go to [Google Play Console](https://play.google.com/console/)
2. Navigate to **Users and permissions**
3. Click **Invite new users**
4. Enter the service account email (from the JSON file)
5. Grant the following permissions:
   - **Release apps to testing tracks** (for internal/alpha/beta)
   - **Release apps to production** (for production releases)
   - **Reply to reviews** (for review management)
   - **View app information and download bulk reports** (for app details and orders)

## 🔒 Environment Variables

| Variable | Description | Required |
| --- | --- | --- |
| `GOOGLE_APPLICATION_CREDENTIALS` | Path to service account JSON key | Yes (or use per-request credentials) |
| `GOOGLE_PLAY_STORE_CREDENTIALS` | Inline JSON credentials string | Alternative to file path |
| `PLAY_STORE_MCP_LOG_LEVEL` | Log level (DEBUG, INFO, WARNING, ERROR) | No (default: INFO) |
| `PLAY_STORE_MCP_DISABLE_DNS_REBINDING` | Disable DNS rebinding protection (for cloud/reverse-proxy deployments) | No |
| `PLAY_STORE_MCP_ADMIN_TOKEN` | Require `Authorization: Bearer <token>` on the `/credentials` endpoint (for deployments behind a reverse proxy) | No |
| `PLAY_STORE_MCP_AUTH_TOKEN` | Require `Authorization: Bearer <token>` on every HTTP request (MCP endpoint included; only `/health` is exempt). `/credentials` checks `PLAY_STORE_MCP_ADMIN_TOKEN` if set, otherwise this token — a loopback peer alone is not trusted when a token exists. Also `--auth-token` | **Required** for network transports on a non-loopback host |
| `PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED` | Set to `1` to allow a non-loopback bind without `PLAY_STORE_MCP_AUTH_TOKEN` (only behind an authenticating proxy). Also `--allow-unauthenticated` | No |
| `PLAY_STORE_MCP_ALLOW_WRITES` | `1` enables the tools that change data (CLI: `--allow-writes`) | No (default: off) |
| `PLAY_STORE_MCP_READ_ONLY` | Keeps writes disabled whatever else is set (CLI: `--read-only`) | No |
| `PLAY_STORE_MCP_UPLOAD_DIR` | Directory upload tools may read files from (APK/AAB/images/mapping/expansion). **Required for uploads over an HTTP transport** — otherwise a remote caller could make the server read and send any local file; unset under `stdio` means unrestricted | No for `stdio`; required for uploads over HTTP |
| `PLAY_STORE_MCP_BIGQUERY_MAX_BYTES_BILLED` | Server-side ceiling for `max_bytes_billed` of `bigquery_execute_query` and `bigquery_delete_rows` (the per-call value is caller-controlled) | No (default: 10000000000 = 10 GB) |
| `PLAY_STORE_MCP_HTTP_TIMEOUT` | Socket read timeout, in seconds, for ordinary Play API calls | No (default: 120) |
| `PLAY_STORE_MCP_UPLOAD_TIMEOUT` | Socket read timeout, in seconds, for artifact uploads (APK, AAB, mapping, expansion, internal app sharing). Play can take many minutes to answer a large upload; when the client gives up first the real HTTP status is lost and the failure looks like a network fault | No (default: 1200) |
| `PLAY_STORE_MCP_DOWNLOAD_DIR` | Directory that APK/AAB downloads are confined to (path-traversal / arbitrary-write protection). Downloads are always confined; defaults to the working directory when unset | No (defaults to cwd); **recommended** for network/hosted deployments — the server warns if unset |
| `PLAY_STORE_GCS_BUCKET` | Play bulk-reports bucket (`gs://pubsite_prod_rev_…`, from Play Console "Copy Cloud Storage URI") for the bulk report tools | Only for the bulk report tools |
| `PLAY_STORE_MCP_ADMOB_TOKEN_FILE` | Where `admob-login` stores the [AdMob](#admob) sign-in | No (default: `~/.config/play-store-mcp/admob-token.json`) |
| `PLAY_STORE_MCP_DEFAULT_PACKAGE` | App used when a **read** tool is called without `package_name`. Write tools always need it, and requests with their own credentials never use the default | No |
| `PLAY_STORE_MCP_PUBLIC_STORE` | `1` turns on the tools that read [public Play Store pages](#public-play-store-pages-opt-in-read-only) (default: off) | No |
| `PLAY_STORE_MCP_CHANGES_IN_REVIEW` | What a commit does when the app has changes in review: `cancel` cancels that review and submits everything (Google's default), `error` refuses the commit. An unknown value counts as `error` | No |
| `PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW` | `1` saves changes that Google will not send for review by itself, which happens after a rejection. You then send them in the Play Console; the result says so. Otherwise such changes fail | No (default: off) |
| `PLAY_STORE_MCP_FAILURE_LOG` | Set to `1` to append failed tool calls to a JSON-lines file. Arguments named like secrets (tokens, credentials, keys) are redacted; other arguments are written | No (default: off) |
| `PLAY_STORE_MCP_FAILURE_LOG_PATH` | Path of that file; it is rotated at 5 MB | No (default: `~/.local/state/play-store-mcp/tool-failures.jsonl`) |
| `CODE_MODE` | Set to `0` to opt out of the code-mode transform and use the classic tool list | No (default: on) |

> **Uploading large bundles:** the MCP *client* also applies its own tool-call
> timeout, which is usually shorter than an upload takes. Raise it alongside
> `PLAY_STORE_MCP_UPLOAD_TIMEOUT` (in Claude Code, `MCP_TOOL_TIMEOUT`, in
> milliseconds) or the client will abandon the call while the server is still
> waiting for Play.

## 🧪 Development

### Setup

```bash
git clone https://github.com/lusky3/play-store-mcp.git
cd play-store-mcp
uv sync --dev
```

### Running Tests

```bash
uv run pytest -v --cov=src/play_store_mcp
```

### Linting

```bash
ruff check src/ tests/
ruff format src/ tests/
```

### Type Checking

```bash
mypy src/
```

## 🐛 Troubleshooting

### Error: "Service account key not found"

Ensure `GOOGLE_APPLICATION_CREDENTIALS` points to a valid JSON file:

```bash
ls -la $GOOGLE_APPLICATION_CREDENTIALS
```

### Error: "The caller does not have permission"

Verify the service account has been granted access in Play Console with the required permissions.

### Error: "Package name not found"

Ensure the app exists in Play Console and the service account has access to it.

## 📄 License

MIT License — see [LICENSE](LICENSE) for details.

Parts of the bulk-report parsing (`src/play_store_mcp/reports.py`) are
adapted from [abd3lraouf-studios/google-play-console-mcp](https://github.com/abd3lraouf-studios/google-play-console-mcp),
Copyright 2026 Abdelraouf Sabri, under the Apache License 2.0 — see
[LICENSES/abd3lraouf-studios-google-play-console-mcp-Apache-2.0.txt](LICENSES/abd3lraouf-studios-google-play-console-mcp-Apache-2.0.txt).
The adapted code was modified.

## 🙏 Acknowledgments

- Connection recovery, failure log and reason codes are based on later versions of [lusky3/play-store-mcp](https://github.com/lusky3/play-store-mcp) (MIT), the project this is a fork of
- The data positions in public Play Store pages follow [RankoR/google-play-scraper](https://github.com/RankoR/google-play-scraper) and [JoMingyu/google-play-scraper](https://github.com/JoMingyu/google-play-scraper) (both MIT); no code was copied
- Inspired by [antoniolg/play-store-mcp](https://github.com/antoniolg/play-store-mcp) (Kotlin)
- Built with the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- Uses the [Google Play Developer API](https://developers.google.com/android-publisher)

## 🤖 AI Usage Disclaimer

Portions of this codebase were generated with the assistance of Large Language Models (LLMs). All AI-generated code has been reviewed and tested to ensure quality and correctness.
