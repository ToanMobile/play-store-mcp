<!-- markdownlint-disable-file MD024 -->
<!-- Keep a Changelog repeats "### Added"/"### Changed"/etc. across versions;
     MD024 (no-duplicate-headings) is disabled for this file by design. -->

# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

> **Breaking — code-mode is now enabled by default.** Clients that expect the
> full 117-tool list (e.g. anything enumerating tools by name) will instead
> see three meta-tools (`search`/`get_schema`/`execute`) unless `CODE_MODE=0`
> is set. See Changed below.

> **Breaking — `get_reviews` returns an object.** It was a list of reviews; it
> is now `{reviews, count, truncated, untrusted_content_note}`, plus `warning`
> when paging stopped early.

> **Breaking — the server is read-only by default.** Write tools need
> `PLAY_STORE_MCP_ALLOW_WRITES=1` or `--allow-writes`. `PLAY_STORE_MCP_READ_ONLY`
> and `--read-only` still win, and a value such as `enabled` now counts as on.

> **Breaking — some results changed.** `get_subscription_status` no longer has
> `cancel_reason` and `payment_state`, and subscriptions no longer have `status`. They were
> always null. `list_voided_purchases` now includes subscription orders. A draft release
> has `rollout_percentage` 0, not 100. `list_subscription_offers` and
> `list_purchase_option_offers` return the number of regions unless `include_regions` is set.
> `list_one_time_products` leaves out regional prices and translations unless
> `include_details` is set.

### Added (fork) — subscription plan transitions, Play Integrity, Play Games, App Distribution, Test Lab
- `schedule_subscription_plan_transition`, `cancel_subscription_plan_transition`,
  `activate_subscription_offer_targeting` and `deactivate_subscription_offer_targeting`: the
  four subscriptionsv2 methods Google added in December 2026. A definite transition cannot be
  undone and needs a `confirm_token`.
- Play Integrity: `decode_integrity_token`, `decode_pc_integrity_token`, `write_device_recall`.
- Play Games Services configuration: list, read, create, change and delete achievements and
  leaderboards. Deleting needs a `confirm_token`.
- Firebase App Distribution: upload builds, notes, distribution, releases, feedback, testers
  and groups. Removing testers and deleting releases or groups need a `confirm_token`. Over
  HTTP an upload reads only from `PLAY_STORE_MCP_UPLOAD_DIR`.
- Firebase Test Lab: device catalog, run a Robo or instrumentation test (billed, so it needs a
  `confirm_token`), read and cancel it. The app and test APK can be files on this machine:
  after the confirmation they are uploaded next to the results, keyed by their SHA-256, never
  overwriting an object.
- The opt-in failure log removes e-mail addresses from arguments, as it removes tokens.

### Fixed (fork) — Play tools hid data or sent the wrong thing
- `update_rollout` to 100% failed when the track still had the previous full release,
  because Google refuses two completed releases. The new release now replaces it.
- `get_subscription_status` had no state, and no order ID since Google moved that field. It
  now returns both, with the `etag` that `defer_subscription_purchase` needs, the price, all
  items and the reason for a cancellation.
- `regions_version` defaulted to `2022/02`, while Play is at `2026/01`. The current version
  is now read from Google, also for batch updates and price migrations that have none.
- `list_voided_purchases` left out subscriptions.
- `promote_release` reset the in-app update priority to 0 and dropped the release name. Of
  a release with several version codes it promoted only one.
- `update_rollout`, `promote_release` and `halt_release` took the first release when a version
  code is in two of them. They now ask for another version code.
- Uploads and `update_testers` discarded the edit when it was unclear if it was saved.
- `halt_release` tries again without the limit to certain countries if Google refuses it.
- `patch_one_time_product` was described as creating products but could not.
- Subscriptions, offers, one-time products, in-app products, orders, purchases, releases,
  users, external transactions, images, generated APKs and recovery actions now come with all their fields: for
  example translations, offer targeting and regions, order totals and tax. A test compares
  them with Google's schema. Names, email and postal addresses of buyers stay out.

### Added (fork) — options of the Play API
- `deploy_app`, `deploy_app_multilang` and `promote_release`: `release_name`,
  `in_app_update_priority`, `draft`, `countries`, `rest_of_world`. `update_rollout`:
  `countries`, `rest_of_world`, `all_countries`.
- `PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW` for apps whose last update was rejected.
- `allow_missing` for the three catalog patches and `update_in_app_product`.
- `list_voided_purchases`: a period and partial refunds. `revoke_subscription_purchase`: one
  item of a purchase. `defer_subscription_purchase`: `validate_only`.
- Device tier config for bundle uploads, the AI declaration for images, automatic prices for
  new and patched in-app products, and account IDs when acknowledging a subscription.

### Added (fork) — AdMob
- `admob_list_accounts`, `admob_list_resources` and `admob_report` read ad revenue,
  inventory and mediation setup.
- `play-store-mcp admob-login CLIENT_FILE` signs in once with read access, because
  the AdMob API does not use service accounts. `doctor` checks that sign-in.
- `admob_create_app`, `admob_create_ad_unit`, `admob_create_ad_unit_mappings`,
  `admob_create_mediation_group`, `admob_update_mediation_group`,
  `admob_create_mediation_experiment` and `admob_stop_mediation_experiment`. They need
  `admob-login --allow-writes`, writes allowed on the server, and access that Google
  gives only to some accounts. Linking an app to its store page, removing a mediation
  line and stopping an experiment need a `confirm_token`.

### Added (fork) — Remote Config and BigQuery deletion
- `get_remote_config`, `list_remote_config_versions`, `update_remote_config` and
  `rollback_remote_config`. Both writes preview old and new values and need a
  `confirm_token`. Google checks a change before the preview, and refuses it if
  somebody published in between.
- `bigquery_delete_rows` deletes the rows that match a condition, after a preview with
  counts and a `confirm_token`. BigQuery has to confirm first that each statement is a
  single `DELETE`. Queries keep the read-only scope.

### Added (fork) — release validation
- `validate_only` for `deploy_app`, `deploy_app_multilang`, `promote_release` and
  `update_rollout`: Google checks the release (`edits.validate`), then the edit is
  discarded. The result has `validated_only: true`.

### Added (fork) — Claude Desktop bundle
- `packaging/mcpb/build.py` packs the macOS binary into a `.mcpb` bundle that asks
  for the key file and leaves writes off. The binary is checked against its
  checksum and the project's version, and smoke-tested again after packing.
- `play-store-mcp --version`. MCP clients now see this version too; they were shown
  the version of FastMCP.
- The getting started guide covers both APIs, the permissions for reading only,
  the reports bucket and `doctor`.

### Added (fork) — write tools
- `update_app_details`, `delete_listing`, `delete_all_listings`, `create_track`,
  `update_release_notes`, `set_expansion_file_reference`,
  `add_externally_hosted_apk`, `batch_update_in_app_products`,
  `acknowledge_subscription_purchase`, `review_refund`.
- `delete_listing`, `delete_all_listings` and `review_refund` need a second call with
  the `confirm_token` of the first, which only previews.
- Not added on purpose: app signing key enrollment and rotation (cannot be
  undone), methods Google marks as deprecated, and the methods for third-party
  app stores.

### Fixed (fork) — results of writes
- Every Play write tool now says that the change may have been applied when Google
  gives no clear answer. Refunds, revocations, user changes and others were
  reported as failed. This also covers a deletion whose repeat finds nothing, and
  an answer that is not from Google. `batch_deploy` stops at such a track.
- Uploads over 100 MB always failed, because the request for the next part was taken
  for a redirect.
- `delete_grant` could remove the whole user if the e-mail address ended in `#` or `?`.
  Such ids are refused, and so are empty ids in any request.
- Purchase tokens no longer appear in error messages and in the server's log.

### Fixed (fork) — writes could be sent twice
- When Google closed a connection without answering, the HTTP library sent the
  request again by itself, including refunds, commits and review replies. Requests
  that are not safe to repeat are now sent once, on a fresh connection.

### Fixed (fork) — `update_listing` lost data
- It cleared the video when `video` was not given, and replaced the texts that
  were not given with empty ones when the current listing could not be read. It now
  patches only the given fields and stops if the listing cannot be read.

### Added (fork) — public Play Store pages
- `get_public_listing`, `list_public_developer_apps` and
  `browse_public_category` read the public pages of any app. Off unless
  `PLAY_STORE_MCP_PUBLIC_STORE=1`. They request only pages that
  play.google.com/robots.txt allows, checked at run time, at most one a second
  and without imitating a browser. A page that cannot be parsed is an error,
  and a value missing from it is null.
- Not added on purpose: store search, keyword ranks, autocomplete, top charts
  and full review lists of other apps. robots.txt disallows their endpoints, and
  Google's terms forbid automated access against it.

### Added (fork) — robustness, read utilities, ASO
- `play_api_get`: any documented GET method of androidpublisher v3 or
  playdeveloperreporting v1beta1 by dotted name, checked against the bundled
  discovery documents. Writes, downloads, unknown parameters and unsafe path
  values are refused before a request is made; `edits.*` reads use a temporary
  edit that is deleted, never committed; responses over 100,000 characters are
  cut.
- ASO tools: `check_aso_metadata`, `list_locale_coverage`,
  `list_store_image_specs`. The limits come from Google's help pages (answers
  9859152 and 9866151, read 2026-12-07) and are cited in the results.
- `play-store-mcp doctor`: checks the credentials, the Reporting and Publisher
  APIs and the bulk reports bucket with GET requests only. Exit code 1 if a
  check failed; `--json` for scripts.
- `PLAY_STORE_MCP_DEFAULT_PACKAGE` makes `package_name` optional on read tools.
  Write tools still require it, and requests with their own credentials never
  use it.
- `PLAY_STORE_MCP_FAILURE_LOG=1` appends failed tool calls to a JSON-lines file
  with secrets redacted (ported from upstream #191; code-mode source is never
  written).
- `PLAY_STORE_MCP_CHANGES_IN_REVIEW=error` refuses a commit while the app has
  changes in review, instead of cancelling that review (from upstream #223).
- Server instructions, five prompts (`release_health_check`, `review_triage`,
  `store_listing_audit`, `publish_screenshots`, `declare_data_safety`) and four
  static resources (`gplay://config`, `gplay://specs/…`).

### Fixed (fork) — key disclosure
- A service account key pasted into `GOOGLE_APPLICATION_CREDENTIALS` (which
  takes a path) was printed in the startup log as part of a "File name too
  long" error. It is now reported as missing credentials, without the value.

### Changed (fork) — robustness
- A connection Google closed while idle no longer breaks every later call:
  all clients drop the dead connection, and repeat the request if it is
  idempotent (based on upstream #189). Timeouts are not repeated. Failing to
  delete a temporary edit no longer hides the result of a read.
- Retries stop after 180 seconds; vitals, review and bucket listings stop
  paging after 180 seconds and return what they have, marked truncated.
- `get_reviews` keeps the pages it already has when a later page fails.
- Review text is stripped of terminal escapes, control characters, bidi
  overrides and invisible tag characters, and results carry a note that it is
  user-written data.
- Error messages of every Google client include Google's reason codes, e.g.
  `[SERVICE_DISABLED]`.

### Added (fork) — Play bulk reports (Cloud Storage)
- Six read-only tools over the developer's reports bucket
  (`PLAY_STORE_GCS_BUCKET` or `bucket=`): `check_reports_access`,
  `list_report_objects`, `get_report_freshness`, `get_stats_report`
  (installs, ratings, crashes, store performance with search terms and UTM,
  subscriptions, retained installers / buyers 7d), `get_review_history`
  (any past month, unlike the 7-day Reviews API) and `get_financial_report`
  (earnings / estimated sales totals per currency, no buyer data).
- Uses the bundled storage v1 discovery document (`objects.list`,
  `objects.get` media) with only the `devstorage.read_only` scope; no new
  dependency. Only `pubsite_prod_…` buckets and the documented report
  directories are read.
- Paths, dimensions and columns follow Google's help page (answer 6135870);
  objects are found by listing and parsing names, so `com.a.app` never reads
  `com.a.app_pro`'s files and undocumented names are not guessed. A month
  with no file is reported as absent, never as zero.
- Limits: downloads over 100 MB refused (listed size checked first, then the
  body), one call reads at most 256 MB downloaded plus decompressed, zip
  archives capped at 20 members, listings bounded to 50 pages (a repeated
  page token marks the listing truncated and never duplicates objects), raw
  rows capped at 1000. Earnings/sales spread over too many files are refused
  rather than totalled partially.
- Stats rows of another package are left out (the file's Package Name is
  checked, which matters for subscriptions where product ids and package
  names can both contain "_"); "-" and "N/A" cells count as blank; per-day
  totals give snapshot columns their real value across all countries.
- `check_reports_access` reports ok only after an object was actually read
  (objects.get), not merely listed; a file replaced between listing and
  reading is looked up again and size-checked before it is read.
- Subscriptions files whose names could belong to a sibling package are
  flagged (`package_ambiguous`) and not counted by `get_report_freshness`.
- `group_by` gives sum, unweighted mean and row count per group, so rates
  are averaged rather than added; earnings `by_package` is ranked by
  transaction count, never by comparing amounts across currencies.
- Requests that bring their own credentials must pass `bucket=`; they never
  fall back to the server's `PLAY_STORE_GCS_BUCKET`.
- Parsing adapted from abd3lraouf-studios/google-play-console-mcp
  (Apache-2.0, notice in `LICENSES/`), modified to match the help page:
  earnings and sales are read from zip archives, earnings are filtered on
  `Package ID`, subscriptions files carry a product id.
- Not yet checked against a real bucket.

### Added (fork) — Publisher API reads
- `get_reviews` returns thumbs up/down counts, the reviewer's device metadata
  (RAM, screen, CPU/GPU) and the original text of translated reviews, and
  takes `min_stars`, `max_stars`, `version_code` and `unreplied_only`
  filters (applied while paging, at most 10 pages per call to spare the
  quota; stops if a page token repeats). Its docs state the API limits: last 7 days
  only, reviews with text only, 200 GET/hour; install counts and store views
  are in no Play API.
- `list_track_releases`: a track's releases with their review/lifecycle
  state (DRAFT … PUBLISHED), no edit needed (ported from upstream, MIT).
- `get_country_availability`: countries a track is available in (temporary
  edit, always deleted).
- `convert_region_prices`: Play's local price in every region for one
  price; a calculation, nothing is changed. The price must be a
  non-negative decimal below 10^12 with at most 9 decimal places (checked
  before any arithmetic, so a huge exponent cannot stall the server).
- `list_subscriptions` omits the ~170 per-region prices of each base plan by
  default (reports `regionalConfigCount`); `include_regional_prices=True`
  restores them (ported from upstream #190, MIT).
- Package and track names are validated before any API call.

### Added (fork) — macOS binary
- `packaging/macos/build.sh` builds a single-file macOS binary with
  PyInstaller (`build` extra) and smoke-tests it over stdio without
  credentials; `packaging/macos/install.sh` installs it to `~/.local/bin`,
  clears the download quarantine flag and prints an `.mcp.json` entry.
  Measured on arm64: 56 MB, ~2 s to a ready MCP server, code-mode works.
  The binary is **ad-hoc signed, not notarized**.
- The build uses `uv sync --locked`, builds in a temp directory and publishes
  to `dist/` only after the smoke test passes, then writes `<binary>.sha256`.
  The smoke test has timeouts, an isolated empty `HOME`/gcloud config, and
  checks that read-only mode blocks a write tool.
- `install.sh` verifies the SHA-256 (`--sha256`, which takes precedence, or
  the `.sha256` file; `--skip-checksum` to opt out) of a private staged copy
  and installs that same copy atomically (temp file + rename), so the file
  cannot be swapped after the check and a client never starts a half-copied
  binary. It refuses a target that is a directory, handles paths starting
  with `-`, ignores `CDPATH`, resolves a relative install dir to an absolute
  path, JSON-escapes it in the printed config, and exits 2 on usage errors or
  a missing file, 3 on a mismatch. A sidecar `.sha256` only proves
  integrity; only `--sha256` from a trusted channel proves authenticity.
  An empty `--sha256`, `--sha256` with `--skip-checksum`, a malformed
  sidecar, or an INSTALL_DIR that is a file or not writable exit 2.
  Options may follow the paths. `--skip-checksum` never overrides a
  sidecar that is present.
- `build.sh` creates OUT_DIR only when publishing, refuses an OUT_DIR that
  is a file or a target that is a directory, and publishes atomically: old checksum removed, then binary and new
  checksum renamed into place, so a binary never sits next to a wrong
  checksum. The smoke test runs the server in an empty temp HOME/TMPDIR/cwd
  with the GCE metadata probe off, requires a real read-only refusal, and
  exits 1 on any failed check.

### Added (fork) — Android Vitals
- Every metric set of the Play Developer Reporting API v1beta1 is now
  reachable: `query_vitals` (any metric set, chosen metrics/dimensions,
  equality filters, user cohort, DAILY/HOURLY) plus `get_slow_start_rate`,
  `get_slow_rendering_rate` (games only), `get_lmk_rate`, `get_error_counts`,
  `get_memory_usage` (anon RSS+swap / bitmap percentiles),
  `list_vitals_anomalies`, `list_reporting_apps` and
  `get_release_filter_options`.
- Rate metric sets return the `*7dUserWeighted` / `*28dUserWeighted` variants
  (the values Play compares with the bad-behavior thresholds).
- Vitals queries follow `nextPageToken` up to `max_rows` (default 1000) and
  report `truncated`; previously `pageSize=days*10` silently cut rows.
- The query window ends at the metric set's own `freshnessInfo.latestEndTime`
  instead of assuming "yesterday".

### Fixed (fork) — Android Vitals
- `get_wakelock_rate` always failed with 400: it asked for
  `stuckBackgroundWakelockRate`, but the metric is `stuckBgWakelockRate`.
  `tests/test_reporting_vitals.py` now checks every metric set, metric,
  dimension and aggregation period against the bundled discovery document.
- Vitals inputs (metric names, dimensions, filter values, version codes,
  cohorts) are validated before any API call, and filter values are
  restricted to a safe character set before being placed in the AIP-160
  filter expression.
- Vitals queries no longer abort when the freshness lookup fails or returns
  a malformed body: they fall back to a safe window (DAILY: yesterday;
  HOURLY: 00:00 UTC today). The lookup does not retry 5xx.
- Pagination is bounded (no-progress and repeated-token guards, a page
  budget), transport errors become clear tool errors, and a failure after
  the first page returns the rows already fetched with `truncated: true` and
  a `warning`. The legacy `get_*_rate` tools and `get_vitals_summary` now
  report `truncated` (and `warning`) too, and are capped at 1,000 rows like
  `query_vitals`. Malformed response pages, repeated metrics or dimensions,
  and a `version_code` that conflicts with `filters.versionCode` are handled
  before they reach the API or the result.

### Security (fork)
- HTTP transports (`sse`/`streamable-http`) support bearer-token auth via
  `PLAY_STORE_MCP_AUTH_TOKEN` / `--auth-token` (constant-time check on every
  request except `/health` and `/credentials`). A non-loopback bind without a
  token now refuses to start unless `PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED=1` /
  `--allow-unauthenticated` is set.
- `apk_manager.sh` validates every package name before it reaches `adb shell`
  (XAPK manifest / OBB-derived names could inject device shell commands).
- `/credentials` requires `PLAY_STORE_MCP_ADMIN_TOKEN`, or else
  `PLAY_STORE_MCP_AUTH_TOKEN`, whenever either is set — a loopback peer is no
  longer trusted alone (same-host tunnels such as cloudflared/ngrok/ssh -R arrive
  as 127.0.0.1). The key is now proven live (an access token is minted) before it
  replaces the shared clients; a non-object body is a 400, not a 500.
- Bearer scheme is case-insensitive, tokens are whitespace-stripped (env and
  CLI), `--auth-token ""` is an error, and websocket scopes without a token are
  closed (1008) instead of passed through.
- Credential headers must decode to a non-empty JSON object: a JSON string was
  treated as a server-side key *file path*, and `{}`/`0`/`[]` silently fell back
  to the server's ambient credentials.
- Uploads over an HTTP transport read files only from `PLAY_STORE_MCP_UPLOAD_DIR`
  (a remote caller could otherwise make the server read and send any local file).
- `bigquery_execute_query`'s `max_bytes_billed` is capped by
  `PLAY_STORE_MCP_BIGQUERY_MAX_BYTES_BILLED` (default 10 GB).
- `apk_manager.sh` refuses XAPKs that contain symlinks (`adb push` followed them
  and copied host files to `/sdcard`), and the OBB package fallback works with
  BSD sed. `ADB`/`TARGET_IP`/`TARGET_PORT` can be overridden from the environment.
- Every tool declares MCP `ToolAnnotations`: the 74 write tools
  `destructiveHint`, the rest `readOnlyHint` (tested against the read-only
  inventory).

### Fixed (fork)
- `deploy_app` and `upload_image` use the long upload timeout (was 120 s).
- `rollout_percentage` must be > 0 (0 produced an `inProgress` release with
  `userFraction` 0, which Play rejects).
- A malformed credentials file is a `PlayStoreClientError` (logged at startup)
  instead of an uncaught exception.
- Docs: 8 undocumented tools added to `docs/tools-reference.md`; README env
  table de-duplicated (`CODE_MODE` default is on).

### Changed (fork)
- Synced 42 commits from upstream `lusky3/play-store-mcp` (through #161) on
  2026-09-14. Merge notes: the fork's shared credential loader
  (`play_store_mcp.credentials`, used by all five API clients) is kept and now
  funnels every branch — dict, JSON string, file path — through
  `from_service_account_info` with upstream's `token_uri` SSRF guard (#147),
  so the guard covers Reporting/BigQuery/Analytics/Crashlytics too, not just
  the Publisher client. Upstream's duplicate `_resolve_credentials*` helpers in
  `client.py` were dropped in favour of that loader; the fork's long-timeout
  upload transport and `_service_lock` double-checked init (#150) coexist.

### Fixed
- Artifact uploads no longer hide the server's answer behind a client-side
  timeout. The API transport used googleapiclient's default 60s socket
  timeout, which a large `.aab` upload routinely outruns, so a Play `500
  INTERNAL` surfaced as `Failed to upload bundle: The read operation timed
  out` — a network-shaped message that points diagnosis in the wrong
  direction. Uploads now go over a transport with a much longer timeout
  (`PLAY_STORE_MCP_UPLOAD_TIMEOUT`, default 1200s; other calls use
  `PLAY_STORE_MCP_HTTP_TIMEOUT`, default 120s), a genuine timeout is reported
  as one and says no HTTP status was received, and upload errors now carry the
  status code (`HTTP 500: ...`) rather than the bare reason.

### Added
- `upload_apk` and `upload_bundle` take `commit` (default `true`). With
  `commit=false` the artifact is uploaded and validated by Play, then the edit
  is discarded: no draft on the Console and no version code consumed, so a
  rejected artifact can be told apart from a failing Play backend without
  burning a version code per attempt. The result reports `committed`.
- Added `list_crashlytics_issues` and `get_crashlytics_issue` so a Crashlytics
  `issue_id` can be discovered and verified from the MCP server instead of the
  Firebase console. Crashlytics and Android Vitals identify the same crash
  under different 32-character hex IDs, and the Crashlytics API rejects a
  foreign ID with an opaque `500 INTERNAL`, so IDs from `list_error_issues`
  could not be used with `close_crashlytics_issue`. Listing is backed by the
  v1alpha `topIssues` report (the API has no `issues.list` method) and supports
  title/stack-trace search plus error-type and state filters. Both tools are
  reads and stay available in read-only mode.
- Added `close_crashlytics_issue`, backed by the Firebase Crashlytics v1alpha
  issue `patch` API, to close fatal-crash and Android-ANR issues. It supports
  file, environment, per-request header, and `/credentials` service-account
  credentials and is blocked by read-only mode.

### Changed
- **Breaking:** `CODE_MODE` now defaults to **enabled** (was opt-in/default-off).
  Set `CODE_MODE=0` (or `false`/`no`/`off`, case-insensitive) to opt out and
  get the classic 117-tool list back. The `execute` meta-tool's sandbox
  (Monty) is now a base dependency — not an optional extra — so every
  install path (`pip install play-store-mcp`, `uvx play-store-mcp`, Docker)
  works out of the box with no separate install step. Read-only enforcement
  still applies inside the sandbox.

### Planned
- Consolidate and reduce the MCP tool surface by grouping
  related operations, to lower per-request tool-list overhead — with no planned
  loss of functionality.

### Dependencies
- Bumped `fastmcp` from the `4.0.0b3`/`b5` betas to the stable GA release
  (`>=4.0.0,<5.0`, currently resolving to `4.0.2`), which migrates to MCP
  Python SDK v2 and the new MCP 2026-07-28 spec (stateless protocol core; no
  more mandatory `initialize`/`Mcp-Session-Id`). FastMCP 4 negotiates the
  best mutual protocol era per client by default, so existing clients still
  on the older handshake keep working unchanged — verified locally: full
  unit suite (728 tests), lint, mypy, both transports (`stdio` and
  `streamable-http`) boot and complete a legacy `initialize` →
  `notifications/initialized` → `tools/list` round trip, the live read-only
  integration suite against a real Play Console app, and the Docker build
  all pass unmodified. Now that FastMCP 4 is GA, the `uvx --from git+URL`
  prerelease limitation noted in earlier releases no longer applies —
  regular installs work without `--prerelease=allow`. `stable` will follow
  in its own release once this has soaked.

## [0.5.0] - 2026-08-14

Adds opt-in **code-mode**, migrates the server onto the standalone **`fastmcp`**
package, hardens shared-client concurrency, and removes the non-functional Vitals
tools.

> **Breaking — Vitals tools removed.** `get_vitals_overview` and
> `get_vitals_metrics` no longer exist (see Removed); they returned placeholder
> data and never called an API.

### Added
- **Experimental code-mode (opt-in):** set `CODE_MODE=1` to expose tools through
  FastMCP's code-mode transform (`search`/`get_schema`/`execute` meta-tools with a
  sandboxed executor) instead of the full tool list, reducing per-request tool-list
  token overhead. Off by default; requires the `play-store-mcp[code-mode]` extra
  (Monty sandbox) for the `execute` tool. This is the first step of the tool-surface
  reduction noted under Planned.

### Changed
- Migrated the server framework from the official MCP SDK's `FastMCP`
  (`mcp.server.fastmcp`) to the standalone `fastmcp` package (v3). Behavior is
  unchanged — all 117 tools, the `/health` and `/credentials` routes,
  per-request header credentials, admin-token auth, read-only mode, and
  DNS-rebinding protection (`PLAY_STORE_MCP_DISABLE_DNS_REBINDING`) are
  preserved. This unblocks the upcoming code-mode capability, which lives only
  in `fastmcp`.
- **Breaking:** APK/AAB downloads are now **always confined to a directory** —
  there is no "write anywhere" mode. The base directory is
  `PLAY_STORE_MCP_DOWNLOAD_DIR` when set, otherwise the server's current working
  directory; a `destination_path` that resolves outside it is rejected. On
  network transports (`--transport sse` / `streamable-http`), setting
  `PLAY_STORE_MCP_DOWNLOAD_DIR` is **recommended** but not required — the server
  logs a warning (rather than refusing to start) when it is unset and falls back
  to the working directory. Point it at a writable directory on cloud/hosted
  deployments (e.g. `/tmp/play-store-downloads` on Render), where the working
  directory may be read-only.

### Removed
- **Breaking:** removed the non-functional `get_vitals_overview` and
  `get_vitals_metrics` tools. They never called an API and returned hardcoded
  placeholder data; Android Vitals requires the separate Play Developer
  Reporting API, which is out of scope for this server.

### Fixed
- `get_order` / `batch_get_orders` now read the real v3 `Order` resource:
  product IDs from `lineItems[].productId` (exposed as `product_ids` /
  `line_items`) and status from the `state` string enum. Previously they read
  non-existent top-level `productId` / `purchaseState` fields, so those values
  were always null against the live API and order state was lost.
- `list_in_app_products` now follows `tokenPagination.nextPageToken` instead of
  returning only the first page (apps with many SKUs were silently truncated).
- `get_reviews` and `list_voided_purchases` now paginate to `max_results`
  across pages via `tokenPagination`, rather than returning a single page.
- `delete_subscription_offer` now returns the parent `product_id` instead of
  mislabeling the deleted `offer_id` as `product_id`.
- Media downloads (`download_generated_apk` / `download_system_apk_variant`) now
  acquire the client's transport lock per chunk, closing a gap in the shared-client
  thread-safety fix: a download concurrent with another call on the shared client
  no longer races on the non-thread-safe `httplib2` transport (which could corrupt
  the downloaded file or raise `ResponseNotReady`).
- The shared (env / `/credentials`) client now serializes its HTTP transport with
  a per-client lock, so concurrent tool calls under network transports no longer
  race on the non-thread-safe `httplib2` connection (which could interleave
  requests or deliver a response to the wrong caller). Per-request header-auth
  clients each get their own client and stay fully concurrent.

### Security
- APK/AAB downloads (`download_generated_apk`, `download_system_apk_variant`)
  now write to a temporary file and atomically rename on success, so a failed
  or unauthorized download can no longer truncate an existing file or leave a
  partial one at the destination.
- Download-destination confinement lives in `PlayStoreClient` and applies to both
  the temporary `.part` file and the final file: every destination is canonicalized
  and verified to stay within the (always-present) base directory before anything
  is written, closing the path-traversal / arbitrary-file-overwrite vector
  (SonarCloud `S2083`). Downloads are always confined — `PLAY_STORE_MCP_DOWNLOAD_DIR`
  when set, otherwise the working directory.
- Documented that the server-side credential fallback
  (`GOOGLE_PLAY_STORE_CREDENTIALS` / `/credentials`) is a process-global client
  shared by every request that omits a credential header; multi-tenant
  deployments should leave it unset so a missing header fails closed rather than
  running under a shared identity.
- Recommend pairing code-mode with `--read-only` / `PLAY_STORE_MCP_READ_ONLY=1`
  unless writes are needed: one `execute` can invoke up to 50 tool calls
  (including mutations) behind a single approval. Read-only enforcement still
  applies inside the sandbox.

### Dependencies
- Bumped `pyasn1` 0.6.3 → 0.6.4 (CVE-2026-59885, CVE-2026-59886) and
  `cryptography` 49.0.0 → 50.0.0 (PYSEC-2026-3552) — HIGH-severity advisories in
  transitive dependencies (via `google-auth` / `pyjwt[crypto]`). `pip-audit` clean.

## [0.4.0] - 2026-07-02

Major feature expansion: grows from ~24 to **119 MCP tools**, adding broad
coverage of the Google Play Developer API, plus reliability/security hardening
and a full dependency refresh.

> **Note — write endpoints are beta.** The new write/mutating tools in this
> release are covered by unit tests (mocked), but only read-only paths have been
> exercised against the live Play API. Treat create/update/patch/delete/upload/
> purchase-action/migrate tools as beta and
> [open an issue](https://github.com/lusky3/play-store-mcp/issues) for any
> problems. Run with `--read-only` / `PLAY_STORE_MCP_READ_ONLY=1` to disable all
> write operations.

> **Note — tool count.** 119 tools is a large surface for a single MCP server:
> it increases per-request token usage and some clients cap/truncate large tool
> lists. A follow-up release will reduce this.

### Added
- **Purchases & orders:** in-app product purchases (`get`/`acknowledge`/`consume`);
  purchase management (`refund_order`, `cancel`/`defer`/`revoke_subscription_purchase`,
  `get_product_purchase_v2`); `get_review`, `batch_get_orders`.
- **Monetization catalog:** in-app products, subscriptions, subscription base
  plans (incl. price migration), subscription offers, one-time products, and
  one-time product purchase options & offers.
- **Artifacts & uploads:** edit upload pipeline (APKs, app bundles, deobfuscation
  and expansion files); store-listing images; generated APK list + download;
  system APK variants; internal app sharing uploads.
- **Account & configuration:** external transactions (alternative billing);
  device tier configs; app data safety labels; app recovery actions; Play Console
  account access (users & grants).
- **Read-only mode:** `--read-only` / `PLAY_STORE_MCP_READ_ONLY` disables all write
  operations.

### Changed
- Transient errors (429/500/503) are retried with exponential backoff on real API
  calls, and the retry is idempotency-aware — non-idempotent (POST) mutations are
  not retried on an ambiguous 5xx, to avoid duplicate side effects.
- `/credentials` endpoint hardened: optional `PLAY_STORE_MCP_ADMIN_TOKEN`
  (constant-time bearer check) for deployments behind a reverse proxy; blocking
  credential validation moved off the event loop.
- Consistent error contract: read methods raise `PlayStoreClientError` instead of
  leaking raw `HttpError`, and edit transactions are always cleaned up on failure.
- List endpoints now follow `nextPageToken` — fixes silent truncation (including
  the account-access user list).
- CI: PyPI publish gated on tests/lint/type-check; least-privilege Docker workflow
  permissions; pinned `uv`.

### Fixed
- `list_app_recoveries` now sends the API-required `versionCode` (previously
  rejected).
- `__version__` is single-sourced from package metadata (was a stale `0.2.0`).
- Case-insensitive `.aab` detection.
- Subscription `start_time` / `expiry_time` populated from the v2 response.

### Security
- `pyjwt[crypto]>=2.12.0` is now a declared dependency so the CVE-2026-32597 fix
  reaches installs, not just the lockfile.
- Credential-update error responses no longer leak exception text.

### Dependencies
- Refreshed all dependencies to latest, including the majors **mypy 2.x** and
  **protobuf 7.x**. Validated: 697 tests / 100% branch coverage, ruff/mypy clean,
  pip-audit clean, and a live read-only API smoke.

## [0.3.0] - 2026-06-19

Security hardening, dependency upgrades, and CI improvements.

### Added
- Configurable DNS-rebinding protection via the
  `PLAY_STORE_MCP_DISABLE_DNS_REBINDING` environment variable (for cloud /
  reverse-proxy deployments).

### Changed
- Upgraded `mcp` 1.26.0 → 1.28.0 and `cryptography` 46.0.7 → 49.0.0.
- Hardened CI workflows, suppressed scanner false positives, and addressed
  code-review findings.

## [0.2.0] and earlier

See the [GitHub Releases](https://github.com/lusky3/play-store-mcp/releases) page.

[Unreleased]: https://github.com/lusky3/play-store-mcp/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/lusky3/play-store-mcp/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/lusky3/play-store-mcp/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/lusky3/play-store-mcp/compare/v0.2.0...v0.3.0
