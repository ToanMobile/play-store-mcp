# Getting Started

## Prerequisites

1. **Google Cloud Project** with the Google Play Developer API enabled
2. **Service Account** with access to your Play Console
3. **Python 3.11+**, `uvx`, or **Docker** installed (not needed for the macOS binary or the
   Claude Desktop bundle, see the README)

## Installation

=== "uvx (Recommended)"

    ```bash
    uvx play-store-mcp
    ```

    No installation needed — uvx downloads and runs it directly.

=== "pip"

    ```bash
    pip install play-store-mcp
    play-store-mcp
    ```

=== "Docker"

    ```bash
    docker run -e GOOGLE_APPLICATION_CREDENTIALS=/creds/key.json \
      -v /path/to/service-account.json:/creds/key.json:ro \
      ghcr.io/lusky3/play-store-mcp:latest
    ```

=== "From Source"

    ```bash
    git clone https://github.com/lusky3/play-store-mcp.git
    cd play-store-mcp
    pip install -e .
    play-store-mcp
    ```

## Google Cloud Setup

### 1. Create a Service Account

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create or select a project
3. Enable the **Google Play Android Developer API** and the **Google Play Developer Reporting
   API** (the second one is for Android vitals)
4. Navigate to **IAM & Admin** → **Service Accounts**
5. Create a new service account
6. Download the JSON key file. Keep it outside your repositories and never commit it

### 2. Grant Play Console Access

1. Go to [Google Play Console](https://play.google.com/console/)
2. Navigate to **Users and permissions**
3. Click **Invite new users**
4. Enter the service account email (found in the JSON key file)
5. Grant permissions based on what you need:

| Permission | Required For |
|---|---|
| Release apps to testing tracks | Internal, alpha, beta deployments |
| Release apps to production | Production releases |
| Reply to reviews | Review management |
| View app information and download bulk reports | App details, installs and store traffic reports |
| View app quality data | Android vitals |
| View financial data | Orders, earnings and sales reports |

To only read, grant just the "View" permissions you need. Bulk reports need them for the whole
account (*Global*), not for a single app.

### 3. Set Credentials

```bash
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
```

Add this to your shell profile (`.bashrc`, `.zshrc`, etc.) to persist it.

### 4. Find the Reports Bucket (optional)

Installs, store traffic and earnings are in no API, only in monthly files. In Play Console,
open **Download reports**, choose **Copy Cloud Storage URI** and set it:

```bash
export PLAY_STORE_GCS_BUCKET=pubsite_prod_rev_...
```

### 5. Sign In to AdMob (optional)

Ad revenue needs a sign-in of its own, because the AdMob API does not use the service account.
Create an OAuth client of type **Desktop app** (the README's AdMob section has the steps), then:

```bash
play-store-mcp admob-login /path/to/client.json
```

This gives read access. Add `--allow-writes` to create and change ad units and mediation groups too.

## Verify Setup

```bash
play-store-mcp doctor --package com.your.actual.app
```

With the macOS binary or the Claude Desktop bundle there may be no `play-store-mcp` command:
run the binary that you built instead, for `admob-login` too. Set the variables above in that terminal first, because
it does not see what you entered in Claude Desktop.

```bash
dist/play-store-mcp-macos-arm64 doctor --package com.your.actual.app
```

It checks the key, each API and the bucket with read requests only, and says what to fix.
New permissions can take a while to become active.

The server is read-only until you [allow writes](configuration.md#read-only-mode).

Once configured with an MCP client, try a simple tool call:

```
validate_package_name("com.example.myapp")
```

If credentials are working, try:

```
get_app_details("com.your.actual.app")
```
